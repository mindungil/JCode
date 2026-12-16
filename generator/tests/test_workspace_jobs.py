import datetime
import json
import os
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

import workspace_copy
import workspace_jobs


def make_venv(root, packages=("requests-2.32.3", "numpy-2.1.0")):
    (root / "bin").mkdir(parents=True)
    (root / "bin" / "activate").write_text("# activate", encoding="utf-8")
    (root / "bin" / "python").symlink_to("/usr/bin/python3")
    (root / "include").mkdir()
    (root / "lib64").symlink_to("lib")
    (root / "pyvenv.cfg").write_text("home = /usr/bin\nversion_info = 3.13.5\n", encoding="utf-8")
    site = root / "lib" / "python3.13" / "site-packages"
    site.mkdir(parents=True)
    for package in packages:
        (site / f"{package}.dist-info").mkdir()
        (site / f"{package}.dist-info" / "RECORD").write_text("x", encoding="utf-8")
    (site / "big.so").write_bytes(b"\0" * 4096)


def course(generator, monkeypatch, tmp_path, students=("20260001", "20260002", "20260003")):
    monkeypatch.setattr(generator, "NFS_MOUNT_PATH", str(tmp_path))
    monkeypatch.setattr(generator, "COURSE_NAMESPACE_PREFIX", "jcode-")
    monkeypatch.setattr(generator, "get_workspace_archive_root", lambda: tmp_path / "archive")
    monkeypatch.setenv("NFS_MOUNT_PATH", str(tmp_path))
    monkeypatch.setenv("WORKSPACE_ARCHIVE_FREE_MARGIN_BYTES", "0")
    monkeypatch.setenv("WORKSPACE_ARCHIVE_FREE_MARGIN_RATIO", "0")
    monkeypatch.setattr(os, "chown", lambda *_args, **_kwargs: None)
    paths = []
    for number in students:
        assignment = tmp_path / "workspace" / f"os-1-{number}" / "assignment-7"
        assignment.mkdir(parents=True)
        (assignment / "answer.py").write_text(number, encoding="utf-8")
        paths.append(assignment)
    return paths


# ------------------------------------------------------------------ copy engine

def test_copy_tree_replaces_virtualenv_with_package_list(tmp_path):
    source = tmp_path / "src"
    (source / "pkg").mkdir(parents=True)
    (source / "pkg" / "main.py").write_text("print(1)", encoding="utf-8")
    (source / "link").symlink_to("pkg/main.py")
    make_venv(source / ".venv")

    report = workspace_copy.copy_tree(source, tmp_path / "dst")

    destination = tmp_path / "dst"
    assert (destination / "pkg" / "main.py").read_text(encoding="utf-8") == "print(1)"
    assert os.readlink(destination / "link") == "pkg/main.py"
    assert sorted(os.listdir(destination / ".venv")) == []
    requirements = (destination / ".venv.requirements.txt").read_text(encoding="utf-8")
    assert "requests==2.32.3" in requirements and "numpy==2.1.0" in requirements
    manifest = json.loads((destination / workspace_copy.ARCHIVE_MANIFEST).read_text(encoding="utf-8"))
    assert manifest["excluded_virtualenvs"][0]["path"] == ".venv"
    assert report.files == 1 and not report.partial


@pytest.mark.skipif(os.geteuid() == 0, reason="root can read any file")
def test_unreadable_file_is_listed_instead_of_failing_the_copy(tmp_path):
    source = tmp_path / "src"
    source.mkdir()
    (source / "ok.txt").write_text("ok", encoding="utf-8")
    secret = source / "locked.txt"
    secret.write_text("x", encoding="utf-8")
    secret.chmod(0)
    try:
        report = workspace_copy.copy_tree(source, tmp_path / "dst")
    finally:
        secret.chmod(0o600)

    assert (tmp_path / "dst" / "ok.txt").exists()
    assert report.partial and report.failed[0]["path"] == "locked.txt"
    manifest = json.loads((tmp_path / "dst" / workspace_copy.ARCHIVE_MANIFEST).read_text(encoding="utf-8"))
    assert manifest["failed_files"][0]["path"] == "locked.txt" and manifest["partial"] is True


def test_capacity_check_refuses_copies_that_would_fill_the_volume(tmp_path, monkeypatch):
    monkeypatch.setenv("WORKSPACE_ARCHIVE_FREE_MARGIN_BYTES", str(1 << 60))
    with pytest.raises(workspace_copy.StorageFailure) as error:
        workspace_copy.ensure_capacity(tmp_path, 10, 1)
    assert error.value.code == "insufficient_space"


def test_storage_errno_aborts_instead_of_being_recorded(tmp_path, monkeypatch):
    source = tmp_path / "src"
    source.mkdir()
    (source / "a.txt").write_text("a", encoding="utf-8")

    def full_disk(*_args, **_kwargs):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(workspace_copy.shutil, "copy2", full_disk)
    with pytest.raises(workspace_copy.StorageFailure) as error:
        workspace_copy.copy_tree(source, tmp_path / "dst")
    assert error.value.code == "no_space"


# ------------------------------------------------------------------ batch isolation

def test_one_failing_student_does_not_block_the_others(generator, monkeypatch, tmp_path):
    course(generator, monkeypatch, tmp_path)
    calls = []

    def worker(student_dir):
        calls.append(student_dir.name)
        if student_dir.name.endswith("20260001"):
            raise PermissionError(13, "Permission denied")
        return {"moved": 1}

    key = "00000000-0000-0000-0000-000000000101"
    with pytest.raises(generator.WorkspaceStudentsFailed) as first:
        generator.process_workspace_batch("jcode-os-1", key, "test-isolation", "fp", worker, bounded=False)
    assert first.value.count == 1 and "Permission" in first.value.reason
    state, _ = generator.operation_state_paths(key)
    ledger = json.loads(state.read_text(encoding="utf-8"))
    assert sorted(ledger["processed"]) == ["os-1-20260002", "os-1-20260003"]
    assert list(ledger["failed"]) == ["os-1-20260001"]

    with pytest.raises(generator.WorkspaceStudentsFailed):
        generator.process_workspace_batch("jcode-os-1", key, "test-isolation", "fp", worker, bounded=False)
    # the failing student is retried; finished students are not copied again
    assert calls.count("os-1-20260002") == 1 and calls.count("os-1-20260001") == 2


def test_failed_students_go_last_on_retry(generator, monkeypatch, tmp_path):
    course(generator, monkeypatch, tmp_path)
    monkeypatch.setenv("WORKSPACE_OPERATION_BATCH_SIZE", "1")
    order = []
    broken = {"os-1-20260001"}

    def worker(student_dir):
        order.append(student_dir.name)
        if student_dir.name in broken:
            raise RuntimeError("broken")
        return {"moved": 1}

    key = "00000000-0000-0000-0000-000000000102"
    generator.process_workspace_batch("jcode-os-1", key, "test-order", "fp", worker)
    generator.process_workspace_batch("jcode-os-1", key, "test-order", "fp", worker)
    assert order == ["os-1-20260001", "os-1-20260002"]


def test_storage_failure_stops_the_whole_run(generator, monkeypatch, tmp_path):
    course(generator, monkeypatch, tmp_path)
    calls = []

    def worker(student_dir):
        calls.append(student_dir.name)
        raise workspace_copy.StorageFailure("no_space", "archive")

    with pytest.raises(workspace_copy.StorageFailure):
        generator.process_workspace_batch(
            "jcode-os-1", "00000000-0000-0000-0000-000000000103", "test-storage", "fp", worker, bounded=False
        )
    assert len(calls) == 1


def test_repeated_failures_stop_the_run(generator, monkeypatch, tmp_path):
    course(generator, monkeypatch, tmp_path, students=[f"2026000{i}" for i in range(1, 8)])
    monkeypatch.setenv("WORKSPACE_MAX_CONSECUTIVE_FAILURES", "3")

    def worker(_student_dir):
        raise RuntimeError("same failure")

    with pytest.raises(workspace_copy.StorageFailure) as error:
        generator.process_workspace_batch(
            "jcode-os-1", "00000000-0000-0000-0000-000000000104", "test-repeat", "fp", worker, bounded=False
        )
    assert error.value.code == "repeated_student_failures"


def test_finalize_job_copies_without_virtualenv(generator, monkeypatch, tmp_path):
    assignments = course(generator, monkeypatch, tmp_path, students=("20260001",))
    make_venv(assignments[0] / ".venv")
    spec = {
        "operation": "finalize-assignment",
        "operation_key": "00000000-0000-0000-0000-000000000105",
        "fingerprint": "fp",
        "namespace": "jcode-os-1",
        "request": {
            "course_id": 1, "namespace": "jcode-os-1", "workspace_key": "assignment-7",
            "finalization_generation": 1, "retention_days": 90,
        },
    }
    progress = generator.WorkspaceProgress()
    result = generator.run_workspace_operation(spec, progress, lambda: False)

    final = tmp_path / "archive" / "final" / "os-1" / "assignment-7" / "1" / "os-1-20260001"
    assert result["completed"] is True and result["moved"] == 1
    assert (final / "answer.py").read_text(encoding="utf-8") == "20260001"
    assert not (final / ".venv" / "lib").exists() and (final / ".venv.requirements.txt").exists()
    assert (assignments[0] / ".venv" / "pyvenv.cfg").exists()  # the live workspace keeps it
    assert progress.files >= 1 and progress.students == 1
    assert not list((final.parent).glob(".*partial*"))


def test_lost_lease_never_publishes_a_copy(generator, tmp_path):
    source = tmp_path / "src"
    source.mkdir()
    (source / "a.txt").write_text("a", encoding="utf-8")
    destination = tmp_path / "archive" / "dst"

    def fence():
        raise workspace_copy.StorageFailure("lease_lost", "test")

    token = workspace_copy.FENCE.set(fence)
    try:
        with pytest.raises(workspace_copy.StorageFailure):
            generator.copy_directory_immutable(source, destination, {"k": 1})
    finally:
        workspace_copy.FENCE.reset(token)
    assert not destination.exists()
    assert not list(destination.parent.glob(".*partial*"))


def test_stalled_copy_stops_renewing_its_lock(generator, monkeypatch, tmp_path):
    lock = tmp_path / "op.lock"
    owner = generator.try_acquire_directory_lock(lock, 3)
    old = time.time() - 100
    os.utime(lock, (old, old))
    progress = generator.WorkspaceProgress()
    progress.last_progress -= 10_000
    monkeypatch.setattr(generator, "workspace_stall_seconds", lambda: 60)
    with generator.keep_directory_lock_alive(lock, 3, owner, progress):
        time.sleep(2.5)
        assert lock.stat().st_mtime < time.time() - 50
    progress = generator.WorkspaceProgress()
    owner = generator.try_acquire_directory_lock(lock, 3)
    os.utime(lock, (old, old))
    with generator.keep_directory_lock_alive(lock, 3, owner, progress):
        time.sleep(2.5)
        assert lock.stat().st_mtime > time.time() - 5


# ------------------------------------------------------------------ Job spec and API

GENERATOR_POD = {
    "spec": {
        "serviceAccountName": "jcode-workspace-v2",
        "securityContext": {"fsGroup": 1000},
        "imagePullSecrets": [{"name": "pull"}],
        "volumes": [
            {"name": "workspace-storage", "persistentVolumeClaim": {"claimName": "jcode-vol-pvc"}},
            {"name": "kube-api-access", "projected": {"sources": []}},
        ],
        "containers": [{
            "name": "jcode-generator",
            "image": "harbor.example/jcode-generator@sha256:abc",
            "envFrom": [{"configMapRef": {"name": "cm"}}, {"secretRef": {"name": "secret"}}],
            "env": [
                {"name": "NFS_MOUNT_PATH", "value": "/nfs-data"},
                {"name": "GENERATOR_SERVICE_SECRET", "valueFrom": {"secretKeyRef": {"name": "s", "key": "k"}}},
            ],
            "volumeMounts": [
                {"name": "workspace-storage", "mountPath": "/nfs-data"},
                {"name": "kube-api-access", "mountPath": "/var/run/secrets/kubernetes.io/serviceaccount"},
            ],
            "securityContext": {"runAsUser": 1000},
        }],
    }
}


def test_job_spec_is_suspended_and_carries_no_credentials(monkeypatch):
    monkeypatch.setattr(workspace_jobs, "_own_pod", lambda: GENERATOR_POD)
    job = workspace_jobs.build_job("finalize-assignment", "00000000-0000-0000-0000-000000000201", "fp",
                                   "jcode-os-1", {"course_id": 1})
    pod = job["spec"]["template"]["spec"]
    container = pod["containers"][0]
    assert job["spec"]["suspend"] is True
    assert job["metadata"]["labels"]["jcode.io/priority"] == "normal"
    assert job["metadata"]["labels"]["kueue.x-k8s.io/queue-name"] == "workspace-jobs"
    assert pod["automountServiceAccountToken"] is False
    assert [volume["name"] for volume in pod["volumes"]] == ["workspace-storage"]
    assert [mount["name"] for mount in container["volumeMounts"]] == ["workspace-storage"]
    assert all("secretRef" not in item for item in container["envFrom"])
    names = [item["name"] for item in container["env"]]
    assert "GENERATOR_SERVICE_SECRET" not in names and "WORKSPACE_JOB_SPEC" in names
    assert container["image"] == "harbor.example/jcode-generator@sha256:abc"
    assert container["command"] == ["python", "-m", "workspace_jobs", "run"]
    rules = job["spec"]["podFailurePolicy"]["rules"]
    assert rules[0]["action"] == "Ignore" and rules[1]["onExitCodes"]["values"] == [2, 3, 5]
    assert json.loads(next(e["value"] for e in container["env"] if e["name"] == "WORKSPACE_JOB_SPEC"))["namespace"] == "jcode-os-1"


def fake_job(name, state="queued", priority="normal", created=0, fingerprint="fp"):
    conditions = []
    if state in ("succeeded", "failed"):
        conditions.append(SimpleNamespace(type="Complete" if state == "succeeded" else "Failed",
                                          status="True", reason="BackoffLimitExceeded",
                                          last_transition_time=None))
    return SimpleNamespace(
        metadata=SimpleNamespace(
            name=name, labels={"jcode.io/priority": priority, "jcode.io/operation": "finalize-assignment"},
            annotations={"jcode.io/fingerprint": fingerprint}, resource_version="1",
            creation_timestamp=datetime.datetime.fromtimestamp(1_700_000_000 + created, datetime.timezone.utc),
            deletion_timestamp=None,
        ),
        spec=SimpleNamespace(suspend=state == "queued"),
        status=SimpleNamespace(conditions=conditions, start_time=None, completion_time=None),
    )


class FakeBatch:
    def __init__(self, jobs=()):
        self.jobs = {job.metadata.name: job for job in jobs}
        self.created, self.deleted, self.patched = [], [], []

    def read_namespaced_job(self, name, namespace):
        if name not in self.jobs:
            raise workspace_jobs.ApiException(status=404)
        return self.jobs[name]

    def create_namespaced_job(self, namespace, body):
        self.created.append(body)
        self.jobs[body["metadata"]["name"]] = fake_job(body["metadata"]["name"])

    def delete_namespaced_job(self, name, namespace, propagation_policy=None):
        self.deleted.append(name)
        self.jobs.pop(name, None)

    def list_namespaced_job(self, namespace, label_selector=None):
        return SimpleNamespace(items=list(self.jobs.values()))

    def patch_namespaced_job(self, name, namespace, body):
        self.patched.append(name)
        self.jobs[name].spec.suspend = body["spec"]["suspend"]


def test_submit_creates_once_then_reports_queue_and_result(monkeypatch, tmp_path):
    monkeypatch.setenv("NFS_MOUNT_PATH", str(tmp_path))
    monkeypatch.setattr(workspace_jobs, "_own_pod", lambda: GENERATOR_POD)
    batch = FakeBatch([fake_job("wsjob-other", priority="high", created=-10)])
    monkeypatch.setattr(workspace_jobs.client, "BatchV1Api", lambda: batch)
    key = "00000000-0000-0000-0000-000000000202"
    prepared = []

    first = workspace_jobs.submit_or_poll("finalize-assignment", key, "fp", "jcode-os-1", {}, lambda: prepared.append(1))
    second = workspace_jobs.submit_or_poll("finalize-assignment", key, "fp", "jcode-os-1", {}, lambda: prepared.append(1))
    assert first["completed"] is False and first["retry_after_seconds"] == 30
    assert second["queue_position"] == 2  # behind the high-priority restore
    assert prepared == [1] and len(batch.created) == 1

    name = workspace_jobs.job_name(key)
    batch.jobs[name] = fake_job(name, state="succeeded")
    workspace_jobs.write_result(key, "finalize-assignment", "fp", {"processed": 3, "total": 3, "moved": 3})
    done = workspace_jobs.submit_or_poll("finalize-assignment", key, "fp", "jcode-os-1", {}, lambda: None)
    assert done == {"processed": 3, "total": 3, "moved": 3, "completed": True}

    # after the Job's TTL the stored result still answers
    batch.jobs.pop(name)
    again = workspace_jobs.submit_or_poll("finalize-assignment", key, "fp", "jcode-os-1", {}, lambda: None)
    assert again["completed"] is True and len(batch.created) == 1


def test_failed_job_is_removed_and_reported(monkeypatch, tmp_path):
    monkeypatch.setenv("NFS_MOUNT_PATH", str(tmp_path))
    key = "00000000-0000-0000-0000-000000000203"
    name = workspace_jobs.job_name(key)
    batch = FakeBatch([fake_job(name, state="failed")])
    monkeypatch.setattr(workspace_jobs.client, "BatchV1Api", lambda: batch)
    monkeypatch.setattr(workspace_jobs, "termination_details",
                        lambda _api, _name: {"status": 507, "reason": "storage:insufficient_space:"})
    monkeypatch.setattr(workspace_jobs.client, "CoreV1Api", lambda: None)
    from fastapi import HTTPException

    with pytest.raises(HTTPException) as error:
        workspace_jobs.submit_or_poll("finalize-assignment", key, "fp", "jcode-os-1", {}, lambda: None)
    assert error.value.status_code == 507
    assert batch.deleted == [name]


def test_reused_key_with_other_request_is_rejected(monkeypatch, tmp_path):
    monkeypatch.setenv("NFS_MOUNT_PATH", str(tmp_path))
    key = "00000000-0000-0000-0000-000000000204"
    batch = FakeBatch([fake_job(workspace_jobs.job_name(key), fingerprint="other")])
    monkeypatch.setattr(workspace_jobs.client, "BatchV1Api", lambda: batch)
    from fastapi import HTTPException

    with pytest.raises(HTTPException) as error:
        workspace_jobs.submit_or_poll("finalize-assignment", key, "fp", "jcode-os-1", {}, lambda: None)
    assert error.value.status_code == 409


# ------------------------------------------------------------------ dispatcher

class FakeLease:
    def __init__(self):
        self.lease = None

    def read_namespaced_lease(self, name, namespace):
        if self.lease is None:
            raise workspace_jobs.ApiException(status=404)
        return self.lease

    def create_namespaced_lease(self, namespace, body):
        self.lease = body

    def replace_namespaced_lease(self, name, namespace, body):
        self.lease = body


def make_dispatcher(monkeypatch, batch):
    monkeypatch.setattr(workspace_jobs.client, "BatchV1Api", lambda: batch)
    monkeypatch.setattr(workspace_jobs.client, "CoordinationV1Api", FakeLease)
    return workspace_jobs.Dispatcher()


def test_dispatcher_admits_by_priority_then_age_within_slots(monkeypatch):
    batch = FakeBatch([
        fake_job("wsjob-archive", priority="low", created=0),
        fake_job("wsjob-final-new", priority="normal", created=20),
        fake_job("wsjob-final-old", priority="normal", created=10),
        fake_job("wsjob-restore", priority="high", created=30),
    ])
    dispatcher = make_dispatcher(monkeypatch, batch)
    dispatcher.tick()
    assert batch.patched == ["wsjob-restore"]
    dispatcher.tick()  # the slot is taken
    assert batch.patched == ["wsjob-restore"]
    batch.jobs["wsjob-restore"] = fake_job("wsjob-restore", state="succeeded")
    dispatcher.tick()
    assert batch.patched == ["wsjob-restore", "wsjob-final-old"]
    assert dispatcher.snapshot["queued"] == {("finalize-assignment", "normal"): 1, ("finalize-assignment", "low"): 1}


def test_dispatcher_without_lease_only_observes(monkeypatch):
    batch = FakeBatch([fake_job("wsjob-a")])
    dispatcher = make_dispatcher(monkeypatch, batch)
    now = datetime.datetime.now(datetime.timezone.utc)
    dispatcher.coordination.lease = SimpleNamespace(spec=SimpleNamespace(
        holder_identity="other", renew_time=now, lease_duration_seconds=30, acquire_time=now))
    dispatcher.tick()
    assert batch.patched == [] and dispatcher.snapshot["leader"] == 0


def test_dispatcher_counts_each_finished_job_once_and_not_after_restart(monkeypatch):
    batch = FakeBatch([fake_job("wsjob-old", state="succeeded")])
    dispatcher = make_dispatcher(monkeypatch, batch)
    counted = []
    dispatcher.finished = SimpleNamespace(add=lambda value, labels: counted.append(labels))
    dispatcher.run_time = SimpleNamespace(record=lambda value, labels: None)
    dispatcher.tick()  # seeds: the Job finished before this dispatcher started
    batch.jobs["wsjob-new"] = fake_job("wsjob-new", state="failed")
    batch.jobs["wsjob-new"].status.start_time = None
    dispatcher.tick()
    dispatcher.tick()
    assert counted == [{"operation": "finalize-assignment", "result": "failed", "reason": "BackoffLimitExceeded"}]



def test_dispatcher_under_kueue_never_releases_jobs_and_counts_admissions_once(monkeypatch):
    monkeypatch.setenv("WORKSPACE_DISPATCHER_ADMIT", "false")
    batch = FakeBatch([fake_job("wsjob-running-before", state="running"), fake_job("wsjob-q", created=10)])
    dispatcher = make_dispatcher(monkeypatch, batch)
    admitted, waits = [], []
    dispatcher.admissions = SimpleNamespace(add=lambda value, labels: admitted.append(labels["operation"]))
    dispatcher.wait = SimpleNamespace(record=lambda value, labels: waits.append(value))
    dispatcher.tick()  # seeds: the running Job was admitted before this dispatcher started
    assert batch.patched == [] and admitted == []
    assert dispatcher.snapshot["leader"] == 1  # liveness for alerting still comes from the Lease
    kueue_admitted = fake_job("wsjob-q", state="running", created=10)
    kueue_admitted.status.start_time = datetime.datetime.fromtimestamp(1_700_000_070, datetime.timezone.utc)
    batch.jobs["wsjob-q"] = kueue_admitted
    dispatcher.tick()
    dispatcher.tick()
    assert batch.patched == [] and admitted == ["finalize-assignment"] and waits == [60.0]
    assert dispatcher.snapshot["queued"] == {} and dispatcher.snapshot["running"] == {
        ("finalize-assignment", "normal"): 2}

# ------------------------------------------------------------------ review regressions (12-16)

def make_student_venv_project(root):
    """A student who ran ``python -m venv myproject`` and kept their code inside it."""
    make_venv(root)
    (root / "main.py").write_text("print('mine')", encoding="utf-8")
    (root / "data").mkdir()
    (root / "data" / "input.txt").write_text("42", encoding="utf-8")
    (root / "lib" / "python3.13" / "site-packages" / "big.so").write_bytes(b"\0" * 10)


def test_student_files_inside_a_virtualenv_are_copied(tmp_path):
    source = tmp_path / "src"
    make_student_venv_project(source / "myproject")

    report = workspace_copy.copy_tree(source, tmp_path / "dst")

    copied = tmp_path / "dst" / "myproject"
    assert (copied / "main.py").read_text(encoding="utf-8") == "print('mine')"
    assert (copied / "data" / "input.txt").read_text(encoding="utf-8") == "42"
    for managed in ("bin", "lib", "lib64", "include", "pyvenv.cfg"):
        assert not os.path.lexists(copied / managed), managed
    assert (tmp_path / "dst" / "myproject.requirements.txt").exists()
    assert report.files == 2
    assert workspace_copy.is_complete_copy(source, tmp_path / "dst")


def test_virtualenv_at_the_copy_root_keeps_student_files(tmp_path):
    make_student_venv_project(tmp_path / "src")
    workspace_copy.copy_tree(tmp_path / "src", tmp_path / "dst")
    assert (tmp_path / "dst" / "main.py").exists()
    assert not (tmp_path / "dst" / "lib").exists()
    note = (tmp_path / "dst" / workspace_copy.ROOT_VENV_NOTE).read_text(encoding="utf-8")
    assert "requests==2.32.3" in note


def test_user_directories_named_like_venv_parts_are_kept(tmp_path):
    source = tmp_path / "src" / "proj"
    (source / "bin").mkdir(parents=True)
    (source / "bin" / "tool.sh").write_text("echo", encoding="utf-8")  # no activate script
    (source / "lib").mkdir()
    (source / "lib" / "mylib.c").write_text("int x;", encoding="utf-8")  # not python* only
    (source / "pyvenv.cfg").write_text("version = 3.12\n", encoding="utf-8")
    workspace_copy.copy_tree(tmp_path / "src", tmp_path / "dst")
    assert (tmp_path / "dst" / "proj" / "bin" / "tool.sh").exists()
    assert (tmp_path / "dst" / "proj" / "lib" / "mylib.c").exists()


def test_same_volume_move_prunes_only_virtualenv_tooling(generator, tmp_path):
    source = tmp_path / "workspace" / "s1" / "assignment-1"
    make_student_venv_project(source / "myproject")
    destination = tmp_path / "archive" / "s1" / "assignment-1"
    generator.move_directory_safely(source, destination, {"k": 1})
    assert not source.exists()
    assert (destination / "myproject" / "main.py").exists()
    assert not (destination / "myproject" / "lib").exists()
    assert json.loads((destination / ".retention.json").read_text(encoding="utf-8")) == {"k": 1}


def _force_cross_volume(monkeypatch, generator, source):
    real_rename = Path.rename

    def rename(self, target):
        if self == source and Path(target).parent != source.parent:
            raise OSError(18, "Invalid cross-device link")
        return real_rename(self, target)

    monkeypatch.setattr(Path, "rename", rename)


def test_cross_volume_move_keeps_student_files_and_removes_source(generator, monkeypatch, tmp_path):
    source = tmp_path / "workspace" / "s1" / "assignment-1"
    make_student_venv_project(source / "myproject")
    (source / "answer.py").write_text("x", encoding="utf-8")
    destination = tmp_path / "archive" / "s1" / "assignment-1"
    _force_cross_volume(monkeypatch, generator, source)
    monkeypatch.setenv("WORKSPACE_ARCHIVE_FREE_MARGIN_BYTES", "0")
    monkeypatch.setenv("WORKSPACE_ARCHIVE_FREE_MARGIN_RATIO", "0")

    generator.move_directory_safely(source, destination, {"k": 1})

    assert not source.exists()
    assert (destination / "myproject" / "main.py").read_text(encoding="utf-8") == "print('mine')"
    assert (destination / "myproject" / "data" / "input.txt").exists()
    assert (destination / "answer.py").exists()
    assert not list(source.parent.iterdir())  # no hidden leftover either


def test_move_interrupted_after_publish_is_finished_on_retry(generator, monkeypatch, tmp_path):
    source = tmp_path / "workspace" / "s1" / "assignment-1"
    source.mkdir(parents=True)
    (source / "answer.py").write_text("x", encoding="utf-8")
    destination = tmp_path / "archive" / "s1" / "assignment-1"
    destination.parent.mkdir(parents=True)
    workspace_copy.copy_tree(source, destination)  # published; the source removal never ran

    generator.move_directory_safely(source, destination, {"k": 1})
    assert not source.exists() and (destination / "answer.py").exists()


def test_move_refuses_when_both_exist_and_the_archive_is_not_a_copy(generator, tmp_path):
    source = tmp_path / "workspace" / "s1" / "assignment-1"
    source.mkdir(parents=True)
    (source / "answer.py").write_text("new work", encoding="utf-8")
    destination = tmp_path / "archive" / "s1" / "assignment-1"
    destination.mkdir(parents=True)
    (destination / "answer.py").write_text("old", encoding="utf-8")

    with pytest.raises(generator.HTTPException) as error:
        generator.move_directory_safely(source, destination, {"k": 1})
    assert error.value.status_code == 409
    assert (source / "answer.py").read_text(encoding="utf-8") == "new work"


def test_archive_retry_after_interrupted_source_removal_completes(generator, monkeypatch, tmp_path):
    assignments = course(generator, monkeypatch, tmp_path, students=("20260001",))
    student_dir = assignments[0].parent
    request = generator.AssignmentArchiveRequest(
        course_id=1, namespace="jcode-os-1", workspace_key="assignment-7", retention_days=90)
    archive = generator.archive_assignment_worker(request, "jcode-os-1", "0" * 36)
    # State left by a pod killed while deleting the renamed-away source.
    destination = tmp_path / "archive" / "os-1" / student_dir.name / "assignment-7"
    destination.parent.mkdir(parents=True)
    workspace_copy.copy_tree(assignments[0], destination)
    leftover = student_dir / ".assignment-7.moved-abc"
    assignments[0].rename(leftover)

    assert archive(student_dir) == {"archived": 0}
    assert not leftover.exists() and destination.exists()


def test_restore_never_publishes_a_partial_workspace(generator, monkeypatch, tmp_path):
    source = tmp_path / "archive" / "final" / "x"
    source.mkdir(parents=True)
    (source / "a.txt").write_text("a", encoding="utf-8")
    destination = tmp_path / "workspace" / "s1" / "assignment-1"
    destination.parent.mkdir(parents=True)
    monkeypatch.setattr(os, "chown", lambda *_args, **_kwargs: None)
    monkeypatch.setenv("WORKSPACE_ARCHIVE_FREE_MARGIN_BYTES", "0")
    monkeypatch.setenv("WORKSPACE_ARCHIVE_FREE_MARGIN_RATIO", "0")

    def unreadable(*_args, **_kwargs):
        raise PermissionError(13, "Permission denied")

    monkeypatch.setattr(workspace_copy.shutil, "copy2", unreadable)
    with pytest.raises(generator.HTTPException) as error:
        generator.restore_directory_from_archive(source, destination)
    assert error.value.status_code == 409
    assert not destination.exists()
    assert not list(destination.parent.iterdir())


def test_bounded_batch_retries_every_failed_student_and_then_fails(generator, monkeypatch, tmp_path):
    course(generator, monkeypatch, tmp_path)
    monkeypatch.setenv("WORKSPACE_OPERATION_BATCH_SECONDS", "1")
    calls = []

    def worker(student_dir):
        calls.append(student_dir.name)
        if not student_dir.name.endswith("20260003"):
            time.sleep(1.1)  # slower than one bounded batch
            raise RuntimeError("broken")
        return {"moved": 1}

    key = "00000000-0000-0000-0000-000000000201"
    outcomes = []
    for _ in range(6):
        try:
            generator.process_workspace_batch("jcode-os-1", key, "test-rotate", "fp", worker)
            outcomes.append("pending")
        except generator.WorkspaceStudentsFailed:
            outcomes.append("failed")
    # both failing students get retried in turn, and every round without progress is reported
    assert {"os-1-20260001", "os-1-20260002"} <= set(calls[2:])
    assert outcomes[-3:] == ["failed", "failed", "failed"]


def test_unwritable_identity_only_fails_that_student(generator, monkeypatch, tmp_path):
    course(generator, monkeypatch, tmp_path)
    real = generator.ensure_workspace_identity

    def identity(student_dir):
        if student_dir.name.endswith("20260002"):
            raise PermissionError(13, "Permission denied")
        return real(student_dir)

    monkeypatch.setattr(generator, "ensure_workspace_identity", identity)
    with pytest.raises(generator.WorkspaceStudentsFailed) as error:
        generator.process_workspace_batch(
            "jcode-os-1", "00000000-0000-0000-0000-000000000202", "test-identity", "fp",
            lambda _d: {"moved": 1}, bounded=False)
    assert error.value.count == 1
    state, _ = generator.operation_state_paths("00000000-0000-0000-0000-000000000202")
    assert len(json.loads(state.read_text(encoding="utf-8"))["processed"]) == 2


def test_failure_reasons_carry_no_storage_paths(generator):
    error = PermissionError(13, "Permission denied", "/nfs-data/workspace/os-1-202612345/hw 1/a.c")
    _status, reason = generator.describe_student_failure(error)
    assert "/nfs-data" not in reason
    assert generator.redact_reason("x: '/nfs-data/os-1-202612345/my name.c'") == "x: <path>"
    # Student numbers are not secret to operators (12-16): only storage paths are stripped.
    assert generator.redact_reason("보관 경로: os-1-202612345") == "보관 경로: os-1-202612345"


def _job_spec():
    return {"operation": "finalize-assignment", "operation_key": "k" * 20, "fingerprint": "fp",
            "namespace": "jcode-os-1", "request": {}}


def test_job_maps_lease_loss_to_retry_and_strips_details(generator, monkeypatch):
    def lost(*_args):
        raise workspace_copy.StorageFailure("lease_lost", "lock")

    monkeypatch.setattr(generator, "run_workspace_operation", lost)
    code, status, reason, _ = workspace_jobs._execute(
        generator, _job_spec(), generator.WorkspaceProgress(), workspace_jobs.threading.Event())
    assert code == workspace_jobs.EXIT_INTERRUPTED and reason == "lease_lost"

    def full(*_args):
        raise workspace_copy.StorageFailure("no_space", "os-1-202612345/a.c")

    monkeypatch.setattr(generator, "run_workspace_operation", full)
    code, status, reason, _ = workspace_jobs._execute(
        generator, _job_spec(), generator.WorkspaceProgress(), workspace_jobs.threading.Event())
    assert code == workspace_jobs.EXIT_STORAGE and status == 507 and reason == "storage:no_space"

    def crash(*_args):
        raise OSError(5, "weird", "/nfs-data/workspace/os-1-202612345/x")

    monkeypatch.setattr(generator, "run_workspace_operation", crash)
    code, status, reason, _ = workspace_jobs._execute(
        generator, _job_spec(), generator.WorkspaceProgress(), workspace_jobs.threading.Event())
    assert code == workspace_jobs.EXIT_CRASH and "202612345" not in reason and "/nfs-data" not in reason


def test_job_waits_for_a_busy_student_lock_instead_of_failing(generator, monkeypatch):
    calls = []

    def busy_then_done(*_args):
        calls.append(1)
        if len(calls) == 1:
            raise generator.WorkspaceLockBusy()
        return {"completed": True}

    monkeypatch.setattr(generator, "run_workspace_operation", busy_then_done)
    monkeypatch.setattr(workspace_jobs.time, "sleep", lambda _s: None)
    code, _status, _reason, result = workspace_jobs._execute(
        generator, _job_spec(), generator.WorkspaceProgress(), workspace_jobs.threading.Event())
    assert code == workspace_jobs.EXIT_OK and len(calls) == 2

    monkeypatch.setenv("WORKSPACE_JOB_LOCK_WAIT_SECONDS", "0")
    monkeypatch.setattr(generator, "run_workspace_operation",
                        lambda *_a: (_ for _ in ()).throw(generator.WorkspaceLockBusy()))
    code, status, _reason, _ = workspace_jobs._execute(
        generator, _job_spec(), generator.WorkspaceProgress(), workspace_jobs.threading.Event())
    assert code == workspace_jobs.EXIT_BUSY and status == 409


def test_large_files_and_deletes_report_liveness(tmp_path, monkeypatch):
    monkeypatch.setattr(workspace_copy, "LARGE_FILE_BYTES", 1024)
    monkeypatch.setattr(workspace_copy, "COPY_CHUNK_BYTES", 256)
    monkeypatch.setattr(workspace_copy, "ACTIVITY_EVERY", 10)
    source = tmp_path / "src"
    source.mkdir()
    payload = os.urandom(10_000)
    (source / "big.bin").write_bytes(payload)
    for index in range(30):
        (source / f"f{index}").write_text("x", encoding="utf-8")
    calls = []
    token = workspace_copy.PROGRESS.set(lambda files, size: calls.append((files, size)))
    try:
        report = workspace_copy.copy_tree(source, tmp_path / "dst")
        before = len(calls)
        assert workspace_copy.remove_tree(tmp_path / "dst")
    finally:
        workspace_copy.PROGRESS.reset(token)
    assert (tmp_path / "dst").exists() is False
    assert report.bytes == 10_000 + 30
    assert sum(size for _files, size in calls) == 10_000 + 30
    assert sum(files for files, _size in calls) == 31
    assert len([c for c in calls[:before] if c == (0, 2048)]) >= 1  # chunk progress mid-file
    assert len(calls) > before  # deletion signalled liveness
    copied = workspace_copy.copy_tree(source, tmp_path / "again")
    assert (tmp_path / "again" / "big.bin").read_bytes() == payload and copied.files == 31


# ------------------------------------------------------------------ second review (12-16)

@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores directory permissions")
def test_moved_source_with_read_only_folders_is_fully_removed(generator, monkeypatch, tmp_path):
    source = tmp_path / "workspace" / "s1" / "assignment-1"
    (source / "locked" / "deep").mkdir(parents=True)
    (source / "locked" / "deep" / "a.txt").write_text("a", encoding="utf-8")
    (source / "locked" / "deep").chmod(0o555)
    (source / "locked").chmod(0o500)
    destination = tmp_path / "archive" / "s1" / "assignment-1"
    _force_cross_volume(monkeypatch, generator, source)
    monkeypatch.setenv("WORKSPACE_ARCHIVE_FREE_MARGIN_BYTES", "0")
    monkeypatch.setenv("WORKSPACE_ARCHIVE_FREE_MARGIN_RATIO", "0")
    try:
        generator.move_directory_safely(source, destination, {"k": 1})
        assert not source.exists() and not list(source.parent.iterdir())
        assert (destination / "locked" / "deep" / "a.txt").exists()
    finally:
        for path in (destination / "locked" / "deep", destination / "locked"):
            if path.exists():
                path.chmod(0o755)


def test_failed_leftover_removal_is_reported(monkeypatch, tmp_path):
    source = tmp_path / "s1" / "assignment-1"
    source.mkdir(parents=True)
    leftover = tmp_path / "s1" / ".assignment-1.moved-abc"
    leftover.mkdir()
    monkeypatch.setattr(workspace_copy, "remove_tree", lambda _path: False)
    with pytest.raises(OSError):
        workspace_copy.remove_moved_leftovers(source)
    with pytest.raises(OSError):
        workspace_copy.discard_moved_source(source)


def test_student_files_named_python_in_venv_lib_are_kept(tmp_path):
    venv = tmp_path / "src" / "env"
    make_venv(venv)
    (venv / "include" / "python_ext.h").write_text("int y;", encoding="utf-8")
    lib_only = tmp_path / "src" / "env2"
    make_venv(lib_only)
    for child in (lib_only / "lib").iterdir():
        workspace_copy.remove_tree(child)
    (lib_only / "lib" / "python_helpers.py").write_text("x = 1", encoding="utf-8")
    workspace_copy.copy_tree(tmp_path / "src", tmp_path / "dst")
    assert (tmp_path / "dst" / "env" / "include" / "python_ext.h").exists()
    assert (tmp_path / "dst" / "env2" / "lib" / "python_helpers.py").exists()
    assert not (tmp_path / "dst" / "env" / "lib").exists()


@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores directory permissions")
def test_read_only_assignment_folder_is_finalized(generator, monkeypatch, tmp_path):
    assignments = course(generator, monkeypatch, tmp_path, students=("20260001",))
    make_venv(assignments[0] / "sub" / ".venv")
    (assignments[0] / "sub").chmod(0o555)
    assignments[0].chmod(0o555)
    final = generator.resolve_below(tmp_path / "archive", "final/os-1/assignment-7/1/os-1-20260001")
    try:
        assert generator.copy_directory_immutable(assignments[0], final, {"k": 1}) is True
        assert (final / "answer.py").exists() and (final / workspace_copy.ARCHIVE_MANIFEST).exists()
        assert (final / "sub" / ".venv.requirements.txt").exists()
    finally:
        assignments[0].chmod(0o755)
        (assignments[0] / "sub").chmod(0o755)


def test_undecodable_identity_is_treated_as_missing(generator, tmp_path):
    (tmp_path / ".jcode").mkdir()
    (tmp_path / ".jcode" / "workspace-id").write_bytes(b"\xff\xfe")
    assert generator.read_workspace_identity(tmp_path) is None
