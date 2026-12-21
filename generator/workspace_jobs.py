"""Workspace job queue: heavy NFS operations run as Kubernetes Jobs, one at a time.

* The Generator API creates a suspended Job per operation (``submit_or_poll``)
  and answers Backend polls with the Job's state.
* Kueue admits the suspended Jobs (LocalQueue ``workspace-jobs``, one at a time,
  by WorkloadPriorityClass then age).
* The dispatcher (``python -m workspace_jobs dispatch``) reports the queue as
  metrics. With WORKSPACE_DISPATCHER_ADMIT=true (the pre-Kueue mode) it also
  releases suspended Jobs itself, by priority then age, while fewer than
  WORKSPACE_JOB_SLOTS run; a Lease keeps a second dispatcher from admitting too.
  Never run that mode next to Kueue: both would release Jobs.
* The runner (``python -m workspace_jobs run``) is the Job's container.
"""
import contextlib
import datetime
import functools
import hashlib
import json
import logging
import os
import signal
import socket
import sys
import threading
import time
import traceback
from pathlib import Path
from typing import Callable, Dict, List, Optional

from kubernetes import client, config
from kubernetes.client.rest import ApiException

import telemetry

logger = logging.getLogger("workspace_jobs")

JOB_LABEL = "jcode.io/workspace-job"
OPERATION_LABEL = "jcode.io/operation"
PRIORITY_LABEL = "jcode.io/priority"
FINGERPRINT_ANNOTATION = "jcode.io/fingerprint"
TRACEPARENT_ANNOTATION = "jcode.io/traceparent"
SUBMITTED_ANNOTATION = "jcode.io/submitted-at"
ADMITTED_ANNOTATION = "jcode.io/admitted-at"
CONTAINER_NAME = "workspace-job"

# Students waiting on a restore come first; course-end archives can wait.
OPERATION_PRIORITY = {
    "restore-assignment": "high",
    "finalize-assignment": "normal",
    "archive-assignment": "low",
    "archive-student": "low",
}
PRIORITY_RANK = {"high": 300, "normal": 200, "low": 100}

EXIT_OK = 0
EXIT_CRASH = 1
EXIT_REQUEST = 2
EXIT_STORAGE = 3
EXIT_STALLED = 4
EXIT_STUDENTS = 5
EXIT_INTERRUPTED = 6
EXIT_BUSY = 7
TERMINATION_LOG = "/dev/termination-log"
# Bounded label values for jcode.workspace.operation.duration{outcome}.
EXIT_OUTCOMES = {
    EXIT_CRASH: "error",
    EXIT_REQUEST: "rejected",
    EXIT_STORAGE: "storage_failure",
    EXIT_STALLED: "stalled",
    EXIT_STUDENTS: "students_failed",
    EXIT_INTERRUPTED: "interrupted",
    EXIT_BUSY: "lock_busy",
}


def job_namespace() -> str:
    return os.getenv("WORKSPACE_JOB_NAMESPACE") or os.getenv("POD_NAMESPACE") or "watcher"


def job_slots() -> int:
    return max(1, int(os.getenv("WORKSPACE_JOB_SLOTS", "1")))


def dispatcher_admits() -> bool:
    """Whether the dispatcher releases Jobs itself; off once Kueue admits them."""
    return os.getenv("WORKSPACE_DISPATCHER_ADMIT", "true").strip().lower() not in ("false", "0", "no", "off")


def job_name(operation_key: str) -> str:
    return "wsjob-" + hashlib.sha256(operation_key.encode("utf-8")).hexdigest()[:24]


def enabled_for(namespace: str) -> bool:
    if os.getenv("WORKSPACE_JOBS_ENABLED", "false").strip().lower() != "true":
        return False
    allowed = [value.strip() for value in os.getenv("WORKSPACE_JOBS_NAMESPACES", "*").split(",") if value.strip()]
    return "*" in allowed or namespace in allowed


# ---------------------------------------------------------------- state on NFS

def _state_root() -> Path:
    root = Path(os.getenv("NFS_MOUNT_PATH", "/nfs-data").strip()) / ".jcode-operations"
    root.mkdir(parents=True, exist_ok=True)
    return root


def _state_id(operation_key: str) -> str:
    return hashlib.sha256(operation_key.encode("utf-8")).hexdigest()


def result_path(operation_key: str) -> Path:
    return _state_root() / f"{_state_id(operation_key)}.result.json"


def read_result(operation_key: str) -> Optional[dict]:
    try:
        return json.loads(result_path(operation_key).read_text(encoding="utf-8"))
    except (FileNotFoundError, ValueError):
        return None


def write_result(operation_key: str, operation: str, fingerprint: str, result: dict) -> None:
    path = result_path(operation_key)
    temporary = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    temporary.write_text(json.dumps({
        "operation": operation,
        "fingerprint": fingerprint,
        "finished_at": int(time.time()),
        "result": result,
    }, ensure_ascii=False), encoding="utf-8")
    os.replace(temporary, path)


def read_progress(operation_key: str) -> Dict[str, int]:
    try:
        state = json.loads((_state_root() / f"{_state_id(operation_key)}.json").read_text(encoding="utf-8"))
    except (FileNotFoundError, ValueError):
        return {}
    processed = state.get("processed")
    progress = {"processed": len(processed) if isinstance(processed, dict) else 0}
    if isinstance(state.get("total"), int):
        progress["total"] = state["total"]
    if state.get("failed"):
        progress["failed_students"] = len(state["failed"])
    return progress


# ---------------------------------------------------------------- Kubernetes helpers

def _parse_time(value) -> float:
    if value is None:
        return 0.0
    if isinstance(value, datetime.datetime):
        return value.timestamp()
    return datetime.datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp()


def job_state(job) -> str:
    for condition in (job.status.conditions or []) if job.status else []:
        if condition.status == "True" and condition.type == "Complete":
            return "succeeded"
        if condition.status == "True" and condition.type == "Failed":
            return "failed"
    if job.spec.suspend:
        return "queued"
    return "running"


def queue_order_key(job):
    priority = (job.metadata.labels or {}).get(PRIORITY_LABEL, "normal")
    return (-PRIORITY_RANK.get(priority, 0), _parse_time(job.metadata.creation_timestamp), job.metadata.name)


def list_workspace_jobs(batch_api) -> list:
    return batch_api.list_namespaced_job(job_namespace(), label_selector=f"{JOB_LABEL}=true").items


def termination_details(core_api, name: str) -> dict:
    try:
        pods = core_api.list_namespaced_pod(
            job_namespace(), label_selector=f"batch.kubernetes.io/job-name={name}"
        ).items
    except ApiException:
        return {}
    pods.sort(key=lambda pod: _parse_time(pod.metadata.creation_timestamp), reverse=True)
    for pod in pods:
        for status in (pod.status.container_statuses or []) if pod.status else []:
            terminated = status.state.terminated if status.state else None
            if terminated and terminated.message:
                try:
                    return json.loads(terminated.message)
                except ValueError:
                    return {"reason": terminated.message.strip()[-300:]}
    return {}


@functools.lru_cache(maxsize=1)
def _own_pod() -> dict:
    """The Generator API pod, used as the template for Job pods (same image and volumes)."""
    name, namespace = os.getenv("POD_NAME"), os.getenv("POD_NAMESPACE")
    if not name or not namespace:
        raise RuntimeError("POD_NAME과 POD_NAMESPACE가 필요합니다.")
    pod = client.CoreV1Api().read_namespaced_pod(name, namespace)
    return client.ApiClient().sanitize_for_serialization(pod)


def build_job(operation: str, operation_key: str, fingerprint: str, namespace: str,
              request_payload: dict) -> dict:
    template = _own_pod()["spec"]
    source = next(
        (item for item in template["containers"] if item["name"] == os.getenv("WORKSPACE_JOB_TEMPLATE_CONTAINER", "jcode-generator")),
        template["containers"][0],
    )
    pvc_volumes = [volume for volume in template.get("volumes", []) if volume.get("persistentVolumeClaim")]
    pvc_names = {volume["name"] for volume in pvc_volumes}
    # The job needs storage settings only: no service secret, no API token.
    env = [
        item for item in source.get("env", [])
        if not (item.get("valueFrom") or {}).get("secretKeyRef")
        and item["name"] not in ("OTEL_SERVICE_NAME", "JCODE_GENERATOR_ROLE", "WORKSPACE_JOB_SPEC",
                                  "WORKSPACE_JOB_TRACEPARENT")
    ]
    spec = {
        "operation": operation,
        "operation_key": operation_key,
        "fingerprint": fingerprint,
        "namespace": namespace,
        "request": request_payload,
    }
    env.extend([
        {"name": "JCODE_GENERATOR_ROLE", "value": "job"},
        {"name": "OTEL_SERVICE_NAME", "value": "jcode-workspace-job"},
        {"name": "WORKSPACE_JOB_SPEC", "value": json.dumps(spec, ensure_ascii=False, sort_keys=True)},
        {"name": "WORKSPACE_JOB_TRACEPARENT", "value": telemetry.current_traceparent()},
    ])
    priority = OPERATION_PRIORITY.get(operation, "normal")
    labels = {
        JOB_LABEL: "true",
        OPERATION_LABEL: operation,
        PRIORITY_LABEL: priority,
        "app.kubernetes.io/name": "jcode-workspace-job",
        "app.kubernetes.io/part-of": "jcode",
        # Kueue admits the Job through this LocalQueue and orders it by the WorkloadPriorityClass.
        "kueue.x-k8s.io/queue-name": "workspace-jobs",
        "kueue.x-k8s.io/priority-class": f"workspace-{priority}",
    }
    container = {
        "name": CONTAINER_NAME,
        "image": source["image"],
        "imagePullPolicy": source.get("imagePullPolicy", "IfNotPresent"),
        "command": ["python", "-m", "workspace_jobs", "run"],
        "envFrom": [item for item in source.get("envFrom", []) if "secretRef" not in item],
        "env": env,
        "volumeMounts": [mount for mount in source.get("volumeMounts", []) if mount["name"] in pvc_names],
        "resources": {
            "requests": {"cpu": os.getenv("WORKSPACE_JOB_CPU_REQUEST", "200m"),
                         "memory": os.getenv("WORKSPACE_JOB_MEMORY_REQUEST", "256Mi")},
            "limits": {"memory": os.getenv("WORKSPACE_JOB_MEMORY_LIMIT", "1Gi")},
        },
        "securityContext": source.get("securityContext"),
        "terminationMessagePolicy": "FallbackToLogsOnError",
    }
    pod_spec = {
        "restartPolicy": "Never",
        "serviceAccountName": os.getenv("WORKSPACE_JOB_SERVICE_ACCOUNT", "jcode-workspace-job"),
        "automountServiceAccountToken": False,
        "terminationGracePeriodSeconds": int(os.getenv("WORKSPACE_JOB_GRACE_SECONDS", "120")),
        "securityContext": template.get("securityContext"),
        "imagePullSecrets": template.get("imagePullSecrets"),
        "dnsConfig": template.get("dnsConfig"),
        "nodeSelector": template.get("nodeSelector"),
        "tolerations": template.get("tolerations"),
        "volumes": pvc_volumes,
        "containers": [container],
    }
    return {
        "apiVersion": "batch/v1",
        "kind": "Job",
        "metadata": {
            "name": job_name(operation_key),
            "namespace": job_namespace(),
            "labels": labels,
            "annotations": {
                FINGERPRINT_ANNOTATION: fingerprint,
                TRACEPARENT_ANNOTATION: telemetry.current_traceparent(),
                SUBMITTED_ANNOTATION: str(int(time.time())),
            },
        },
        "spec": {
            "suspend": True,
            "backoffLimit": int(os.getenv("WORKSPACE_JOB_BACKOFF_LIMIT", "2")),
            "activeDeadlineSeconds": int(os.getenv("WORKSPACE_JOB_DEADLINE_SECONDS", str(12 * 3600))),
            "ttlSecondsAfterFinished": int(os.getenv("WORKSPACE_JOB_TTL_SECONDS", str(7 * 86400))),
            "podReplacementPolicy": "Failed",
            "podFailurePolicy": {"rules": [
                {"action": "Ignore", "onPodConditions": [{"type": "DisruptionTarget"}]},
                {"action": "FailJob", "onExitCodes": {
                    "containerName": CONTAINER_NAME, "operator": "In",
                    "values": [EXIT_REQUEST, EXIT_STORAGE, EXIT_STUDENTS]}},
            ]},
            "template": {"metadata": {"labels": labels}, "spec": pod_spec},
        },
    }


def submit_or_poll(operation: str, operation_key: str, fingerprint: str, namespace: str,
                   request_payload: dict, before_submit: Callable[[], None]) -> dict:
    """Create the operation's Job on the first call; report its state on later calls.

    Returns the finished result with ``completed: True``, or a pending answer
    with ``retry_after_seconds``. Raises HTTPException when the Job failed, after
    deleting it so the Backend's next attempt starts a fresh Job that resumes
    from the NFS ledger.
    """
    from fastapi import HTTPException

    batch_api = client.BatchV1Api()
    name = job_name(operation_key)
    try:
        job = batch_api.read_namespaced_job(name, job_namespace())
    except ApiException as error:
        if error.status != 404:
            raise
        job = None
    if job is None:
        stored = read_result(operation_key)
        if stored is not None:
            if stored.get("fingerprint") != fingerprint:
                raise HTTPException(status_code=409, detail="Idempotency-Key가 다른 요청에 재사용되었습니다.")
            return {**stored["result"], "completed": True}
        before_submit()
        try:
            batch_api.create_namespaced_job(
                job_namespace(), build_job(operation, operation_key, fingerprint, namespace, request_payload)
            )
            logger.info("Workspace job 등록: operation=%s job=%s", operation, name)
        except ApiException as error:
            if error.status != 409:
                raise
        return {"completed": False, "queued": True, "job_state": "queued",
                "retry_after_seconds": int(os.getenv("WORKSPACE_JOB_QUEUED_POLL_SECONDS", "30"))}

    if (job.metadata.annotations or {}).get(FINGERPRINT_ANNOTATION) != fingerprint:
        raise HTTPException(status_code=409, detail="Idempotency-Key가 다른 요청에 재사용되었습니다.")
    state = job_state(job)
    if job.metadata.deletion_timestamp is not None:
        return {"completed": False, "job_state": "deleting", "retry_after_seconds": 10}
    if state == "succeeded":
        stored = read_result(operation_key)
        if stored is None:
            raise HTTPException(status_code=500, detail="workspace_job_result_missing")
        return {**stored["result"], "completed": True}
    if state == "failed":
        details = termination_details(client.CoreV1Api(), name)
        if not details:
            condition = next((item for item in job.status.conditions or [] if item.type == "Failed"), None)
            details = {"reason": (condition.reason if condition else "") or "job_failed"}
        try:
            batch_api.delete_namespaced_job(name, job_namespace(), propagation_policy="Background")
        except ApiException as error:
            if error.status != 404:
                raise
        status_code = int(details.get("status") or 500)
        logger.warning("Workspace job 실패: operation=%s job=%s reason=%s", operation, name, details.get("reason"))
        raise HTTPException(status_code=status_code if 400 <= status_code < 600 else 500,
                            detail=f"workspace_job_failed:{details.get('reason', 'unknown')}"[:500])
    if state == "queued":
        waiting = sorted(
            (item for item in list_workspace_jobs(batch_api) if job_state(item) == "queued"),
            key=queue_order_key,
        )
        position = next((index + 1 for index, item in enumerate(waiting) if item.metadata.name == name), None)
        return {"completed": False, "queued": True, "job_state": "queued", "queue_position": position,
                "retry_after_seconds": int(os.getenv("WORKSPACE_JOB_QUEUED_POLL_SECONDS", "30"))}
    return {"completed": False, "running": True, "job_state": "running", **read_progress(operation_key),
            "retry_after_seconds": int(os.getenv("WORKSPACE_JOB_RUNNING_POLL_SECONDS", "15"))}


# ---------------------------------------------------------------- runner (Job container)

def _terminate(code: int, status: int, reason: str) -> None:
    try:
        Path(TERMINATION_LOG).write_text(json.dumps({"status": status, "reason": reason[:400]}), encoding="utf-8")
    except OSError:
        pass
    telemetry.shutdown()
    logging.shutdown()
    os._exit(code)


def _execute(main, spec: dict, progress, stop_requested: threading.Event):
    """Run the operation; return (exit code, HTTP-like status, reason, result)."""
    deadline = time.monotonic() + int(os.getenv("WORKSPACE_JOB_LOCK_WAIT_SECONDS", "600"))
    redact = main.redact_reason
    while True:
        busy = False
        try:
            result = main.run_workspace_operation(spec, progress, stop_requested.is_set)
        except main.StorageFailure as error:
            if error.code == "lease_lost":
                # Another runner took over; let the Job retry instead of failing it.
                return EXIT_INTERRUPTED, 503, "lease_lost", None
            status = 507 if error.code.startswith(("no_space", "insufficient")) else 503
            return EXIT_STORAGE, status, f"storage:{error.code}", None
        except main.WorkspaceStudentsFailed as error:
            return EXIT_STUDENTS, error.status_code, redact(f"students_failed:{error.count}:{error.reason}"), None
        except main.WorkspaceLockBusy:
            # A student lock still held, typically by a pod that just died: wait for it.
            busy = True
            result = {}
        except main.HTTPException as error:
            code = EXIT_REQUEST if 400 <= error.status_code < 500 else EXIT_CRASH
            return code, error.status_code, redact(str(error.detail)), None
        except Exception as error:  # noqa: BLE001
            logger.error("Workspace job 예외: %s",
                         redact("".join(traceback.format_exception(type(error), error, error.__traceback__))[-4000:], 4000))
            return EXIT_CRASH, 500, redact(f"{type(error).__name__}: {error}"), None
        if busy or result.get("in_progress"):
            # Another runner (or an old inline request) still holds the lease.
            if time.monotonic() > deadline or stop_requested.is_set():
                return EXIT_BUSY, 409, "operation_lock_busy", None
            progress.advance()  # waiting for a lock is not a stalled copy
            time.sleep(15)
            continue
        if not result.get("completed"):
            if stop_requested.is_set():
                return EXIT_INTERRUPTED, 503, "interrupted", None
            return EXIT_CRASH, 500, "incomplete", None
        return EXIT_OK, 200, "", result


def run() -> int:
    spec = json.loads(os.environ["WORKSPACE_JOB_SPEC"])
    operation = spec["operation"]
    telemetry.setup("jcode-workspace-job")
    import main  # noqa: E402 - imported after telemetry so its logs carry trace ids

    progress = main.WorkspaceProgress()
    stop_requested = threading.Event()
    stall_seconds = main.workspace_stall_seconds()

    def on_sigterm(signum, frame):  # noqa: ARG001
        logger.warning("종료 신호를 받았습니다. 현재 학생까지 처리하고 멈춥니다.")
        stop_requested.set()

    signal.signal(signal.SIGTERM, on_sigterm)

    def watchdog() -> None:
        while not stop_requested.wait(30):
            if progress.idle_seconds() > stall_seconds:
                logger.error("Workspace job 진행 없음 %ds: 중단 후 재시도합니다.", stall_seconds)
                telemetry.record_operation(operation, "stalled", 0.0, "job")
                _terminate(EXIT_STALLED, 503, "no_progress")

    threading.Thread(target=watchdog, name="workspace-job-watchdog", daemon=True).start()
    tracer = telemetry.tracer()
    link = telemetry.link_from_traceparent(os.getenv("WORKSPACE_JOB_TRACEPARENT", ""))
    started = time.monotonic()
    span_scope = (
        tracer.start_as_current_span(f"workspace-job {operation}", links=[link] if link else None)
        if tracer is not None else contextlib.nullcontext()
    )
    with span_scope as span:
        logger.info("Workspace job 시작: operation=%s", operation)
        code, status, reason, result = _execute(main, spec, progress, stop_requested)
        if span is not None:
            span.set_attribute("jcode.operation", operation)
            span.set_attribute("jcode.copied_files", progress.files)
            span.set_attribute("jcode.copied_bytes", progress.bytes)
            span.set_attribute("jcode.students_done", progress.students)
            if code != EXIT_OK:
                from opentelemetry.trace import Status, StatusCode

                span.set_status(Status(StatusCode.ERROR, reason[:200]))
        if code == EXIT_OK:
            write_result(spec["operation_key"], operation, spec["fingerprint"], result)
            logger.info("Workspace job 완료: operation=%s processed=%s total=%s files=%d bytes=%d",
                        operation, result.get("processed"), result.get("total"), progress.files, progress.bytes)
        else:
            logger.error("Workspace job 실패: operation=%s exit=%d reason=%s", operation, code, reason)
    elapsed = time.monotonic() - started
    if code == EXIT_OK:
        telemetry.record_operation(operation, "completed", elapsed, "job")
        telemetry.shutdown()
        return EXIT_OK
    telemetry.record_operation(operation, EXIT_OUTCOMES.get(code, "error"), elapsed, "job")
    _terminate(code, status, reason)
    return code


# ---------------------------------------------------------------- dispatcher (the queue)

class Dispatcher:
    def __init__(self) -> None:
        self.batch = client.BatchV1Api()
        self.coordination = client.CoordinationV1Api()
        self.identity = f"{socket.gethostname()}-{os.getpid()}"
        self.lease_name = os.getenv("WORKSPACE_DISPATCHER_LEASE", "jcode-workspace-dispatcher")
        self.lease_seconds = 30
        self.snapshot: Dict[str, object] = {"queued": {}, "running": {}, "oldest_wait": 0.0, "leader": 0}
        # Finished Jobs already counted; None until the first listing, which only seeds it so
        # a restart does not count Jobs that finished earlier (they live for the Job TTL).
        self.finished_seen: Optional[set] = None
        # Same for Jobs seen running, so an admission by Kueue is counted once.
        self.started_seen: Optional[set] = None
        meter = telemetry.meter()
        self.admissions = meter.create_counter(
            "jcode.workspace.queue.admissions", unit="{job}", description="Jobs released by the dispatcher") if meter else None
        self.wait = meter.create_histogram(
            "jcode.workspace.queue.wait", unit="s", description="Time a job waited in the queue") if meter else None
        # Counted here rather than in the Job: a Job killed by OOM or its deadline cannot report itself.
        self.finished = meter.create_counter(
            "jcode.workspace.queue.finished", unit="{job}", description="Jobs that ended, by result") if meter else None
        self.run_time = meter.create_histogram(
            "jcode.workspace.job.duration", unit="s", description="Run time of finished jobs") if meter else None
        if meter:
            # Start every counter at 0: Prometheus cannot see the first increment of a series
            # that appears with value 1, and these counters only move a few times a day.
            for operation in OPERATION_PRIORITY:
                self.admissions.add(0, {"operation": operation})
                self.finished.add(0, {"operation": operation, "result": "succeeded"})
                for reason in ("PodFailurePolicy", "BackoffLimitExceeded", "DeadlineExceeded"):
                    self.finished.add(0, {"operation": operation, "result": "failed", "reason": reason})
            meter.create_observable_gauge(
                "jcode.workspace.queue.jobs", callbacks=[self._observe_jobs], unit="{job}",
                description="Workspace jobs by state")
            meter.create_observable_gauge(
                "jcode.workspace.queue.oldest_wait", callbacks=[self._observe_oldest], unit="s",
                description="Age of the oldest queued job")
            meter.create_observable_gauge(
                "jcode.workspace.queue.slots", callbacks=[self._observe_slots], unit="{slot}",
                description="Jobs allowed to run at once")

    def _observe_jobs(self, options):  # noqa: ARG002
        from opentelemetry.metrics import Observation

        observations = []
        for state in ("queued", "running"):
            counts = self.snapshot[state]
            for (operation, priority), value in counts.items():
                observations.append(Observation(value, {"state": state, "operation": operation, "priority": priority}))
            if not counts:
                observations.append(Observation(0, {"state": state, "operation": "none", "priority": "none"}))
        return observations

    def _observe_oldest(self, options):  # noqa: ARG002
        from opentelemetry.metrics import Observation

        return [Observation(self.snapshot["oldest_wait"])]

    def _observe_slots(self, options):  # noqa: ARG002
        from opentelemetry.metrics import Observation

        return [Observation(job_slots(), {"leader": str(self.snapshot["leader"])})]

    def hold_lease(self) -> bool:
        now = datetime.datetime.now(datetime.timezone.utc)
        namespace = job_namespace()
        try:
            lease = self.coordination.read_namespaced_lease(self.lease_name, namespace)
        except ApiException as error:
            if error.status != 404:
                raise
            body = client.V1Lease(
                metadata=client.V1ObjectMeta(name=self.lease_name, namespace=namespace),
                spec=client.V1LeaseSpec(holder_identity=self.identity, lease_duration_seconds=self.lease_seconds,
                                        acquire_time=now, renew_time=now),
            )
            try:
                self.coordination.create_namespaced_lease(namespace, body)
                return True
            except ApiException as create_error:
                if create_error.status == 409:
                    return False
                raise
        holder = lease.spec.holder_identity
        renewed = lease.spec.renew_time.timestamp() if lease.spec.renew_time else 0.0
        expired = now.timestamp() - renewed > (lease.spec.lease_duration_seconds or self.lease_seconds)
        if holder != self.identity and not expired:
            return False
        if holder != self.identity:
            lease.spec.acquire_time = now
            lease.spec.holder_identity = self.identity
        lease.spec.renew_time = now
        lease.spec.lease_duration_seconds = self.lease_seconds
        try:
            # replace() carries resourceVersion, so two dispatchers cannot both win.
            self.coordination.replace_namespaced_lease(self.lease_name, namespace, lease)
            return True
        except ApiException as error:
            if error.status == 409:
                return False
            raise

    def count_finished(self, jobs: list) -> None:
        finished = [job for job in jobs if job_state(job) in ("succeeded", "failed")]
        names = {job.metadata.name for job in finished}
        if self.finished_seen is None:
            self.finished_seen = names
            return
        for job in finished:
            if job.metadata.name in self.finished_seen:
                continue
            result = job_state(job)
            labels = {"operation": (job.metadata.labels or {}).get(OPERATION_LABEL, "unknown"), "result": result}
            condition = next((item for item in job.status.conditions or []
                              if item.status == "True" and item.type in ("Complete", "Failed")), None)
            if condition is not None and result == "failed":
                labels["reason"] = condition.reason or "Failed"
            if self.finished is not None:
                self.finished.add(1, labels)
            started = _parse_time(job.status.start_time) if job.status else 0.0
            ended = _parse_time(job.status.completion_time) if result == "succeeded" else (
                _parse_time(condition.last_transition_time) if condition is not None else 0.0)
            if self.run_time is not None and started and ended >= started:
                self.run_time.record(ended - started, {"operation": labels["operation"], "result": result})
            logger.info("Workspace job 종료: job=%s operation=%s result=%s", job.metadata.name,
                        labels["operation"], result)
        self.finished_seen = names

    def count_started(self, running: list) -> None:
        """Record each admission made by Kueue once, when its Job is first seen running."""
        names = {job.metadata.name for job in running}
        if self.started_seen is None:
            self.started_seen = names
            return
        for job in running:
            if job.metadata.name in self.started_seen:
                continue
            operation = (job.metadata.labels or {}).get(OPERATION_LABEL, "unknown")
            started = _parse_time(job.status.start_time) if job.status and job.status.start_time else time.time()
            waited = max(0.0, started - _parse_time(job.metadata.creation_timestamp))
            if self.admissions is not None:
                self.admissions.add(1, {"operation": operation})
                self.wait.record(waited, {"operation": operation})
            logger.info("Workspace job 실행 허가(Kueue): job=%s operation=%s waited=%.0fs", job.metadata.name,
                        operation, waited)
        self.started_seen = names

    def tick(self) -> None:
        admits = dispatcher_admits()
        # Held in both modes: the leader="1" slots series is what alerting watches for liveness.
        leader = self.hold_lease()
        jobs = list_workspace_jobs(self.batch)
        self.count_finished(jobs)
        queued = sorted((job for job in jobs if job_state(job) == "queued"), key=queue_order_key)
        running = [job for job in jobs if job_state(job) == "running"]
        now = time.time()
        admitted: List[str] = []
        if not admits:
            if leader:
                self.count_started(running)
        elif leader:
            for job in queued[: max(0, job_slots() - len(running))]:
                annotations = {ADMITTED_ANNOTATION: str(int(now))}
                body = {"metadata": {"annotations": annotations, "resourceVersion": job.metadata.resource_version},
                        "spec": {"suspend": False}}
                try:
                    self.batch.patch_namespaced_job(job.metadata.name, job_namespace(), body)
                except ApiException as error:
                    if error.status in (404, 409):
                        continue
                    raise
                admitted.append(job.metadata.name)
                operation = (job.metadata.labels or {}).get(OPERATION_LABEL, "unknown")
                waited = now - _parse_time(job.metadata.creation_timestamp)
                if self.admissions is not None:
                    self.admissions.add(1, {"operation": operation})
                    self.wait.record(waited, {"operation": operation})
                logger.info("Workspace job 실행 허가: job=%s operation=%s waited=%.0fs", job.metadata.name, operation, waited)

        def count(items) -> Dict:
            counts: Dict = {}
            for job in items:
                labels = job.metadata.labels or {}
                key = (labels.get(OPERATION_LABEL, "unknown"), labels.get(PRIORITY_LABEL, "normal"))
                counts[key] = counts.get(key, 0) + 1
            return counts

        still_queued = [job for job in queued if job.metadata.name not in admitted]
        self.snapshot = {
            "queued": count(still_queued),
            "running": count(running + [job for job in queued if job.metadata.name in admitted]),
            "oldest_wait": max((now - _parse_time(job.metadata.creation_timestamp) for job in still_queued), default=0.0),
            "leader": int(leader),
        }

    def serve(self) -> None:
        interval = float(os.getenv("WORKSPACE_DISPATCH_INTERVAL_SECONDS", "5"))
        stop = threading.Event()
        signal.signal(signal.SIGTERM, lambda *_: stop.set())
        logger.info("Workspace job dispatcher 시작: slots=%d namespace=%s admits=%s", job_slots(), job_namespace(),
                    dispatcher_admits())
        alive = Path(os.getenv("WORKSPACE_DISPATCHER_ALIVE_FILE", "/tmp/dispatcher-alive"))
        while not stop.is_set():
            try:
                self.tick()
            except Exception:  # noqa: BLE001 - keep the queue alive across API hiccups
                logger.exception("Workspace job dispatcher tick 실패")
            alive.touch()
            stop.wait(interval)
        telemetry.shutdown()


def dispatch() -> int:
    telemetry.setup("jcode-workspace-dispatcher")
    config.load_incluster_config()
    Dispatcher().serve()
    return EXIT_OK


def _configure_logging() -> None:
    telemetry.install_log_trace_context()
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(trace_ref)s%(name)s - %(message)s",
        stream=sys.stdout,
    )


if __name__ == "__main__":
    _configure_logging()
    command = sys.argv[1] if len(sys.argv) > 1 else ""
    if command == "run":
        sys.exit(run())
    if command == "dispatch":
        sys.exit(dispatch())
    print("usage: python -m workspace_jobs run|dispatch", file=sys.stderr)
    sys.exit(EXIT_REQUEST)
