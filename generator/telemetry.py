"""OpenTelemetry setup shared by the Generator API, the workspace jobs and the dispatcher.

Everything degrades to no-ops when OTEL_EXPORTER_OTLP_ENDPOINT is unset or the
OpenTelemetry packages are missing, so tests and local runs need no collector.
"""
import logging
import os
import re
import socket

try:
    from opentelemetry import metrics, trace
    from opentelemetry.trace.propagation.tracecontext import TraceContextTextMapPropagator
except ImportError:  # pragma: no cover - the image always installs OpenTelemetry
    metrics = None
    trace = None
    TraceContextTextMapPropagator = None

_providers = []
_configured = False
_STUDENT_NUMBER = re.compile(r"[0-9]{6,}")


def redact_span_attributes(span) -> None:
    """Replace student-number-like digit runs in a starting span's string attributes.

    Request URLs carry deployment names that embed student numbers in the query
    string (``?deployment_name=jcode-…-<number>-…``); traces must not keep them.
    """
    for key, value in list((getattr(span, "attributes", None) or {}).items()):
        if isinstance(value, str) and _STUDENT_NUMBER.search(value):
            span.set_attribute(key, _STUDENT_NUMBER.sub("<id>", value))


def _trace_ref() -> str:
    if trace is None:
        return ""
    context = trace.get_current_span().get_span_context()
    if not context.is_valid:
        return ""
    return f"[{context.trace_id:032x},{context.span_id:016x}] "


def install_log_trace_context() -> None:
    """Give every log record a ``trace_ref`` attribute ("[trace,span] " or "")."""
    current = logging.getLogRecordFactory()
    if getattr(current, "_jcode_trace_ref", False):
        return

    def factory(*args, **kwargs):
        record = current(*args, **kwargs)
        record.trace_ref = _trace_ref()
        return record

    factory._jcode_trace_ref = True
    logging.setLogRecordFactory(factory)


def enabled() -> bool:
    return _configured


def setup(service_name: str) -> bool:
    """Configure OTLP traces and metrics for this process. Safe to call more than once."""
    global _configured
    if _configured or trace is None or not os.getenv("OTEL_EXPORTER_OTLP_ENDPOINT"):
        return _configured
    from opentelemetry.exporter.otlp.proto.http.metric_exporter import OTLPMetricExporter
    from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
    from opentelemetry.sdk.metrics import MeterProvider
    from opentelemetry.sdk.metrics.export import PeriodicExportingMetricReader
    from opentelemetry.sdk.resources import Resource
    from opentelemetry.sdk.trace import SpanProcessor, TracerProvider
    from opentelemetry.sdk.trace.export import BatchSpanProcessor

    class RedactingSpanProcessor(SpanProcessor):
        def on_start(self, span, parent_context=None):  # noqa: ARG002
            redact_span_attributes(span)

    # One instance per process: uvicorn runs several workers, each with its own counters.
    resource = Resource.create({
        "service.name": os.getenv("OTEL_SERVICE_NAME", service_name),
        "service.namespace": "jcode",
        "service.instance.id": f"{socket.gethostname()}-{os.getpid()}",
    })
    tracer_provider = TracerProvider(resource=resource)
    tracer_provider.add_span_processor(RedactingSpanProcessor())
    tracer_provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter()))
    trace.set_tracer_provider(tracer_provider)
    interval = int(os.getenv("OTEL_METRIC_EXPORT_INTERVAL", "30000"))
    meter_provider = MeterProvider(
        resource=resource,
        metric_readers=[PeriodicExportingMetricReader(OTLPMetricExporter(), export_interval_millis=interval)],
    )
    metrics.set_meter_provider(meter_provider)
    _providers.extend([tracer_provider, meter_provider])
    _configured = True
    return True


def instrument_fastapi(app) -> None:
    if not _configured:
        return
    from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor

    # The ASGI middleware re-sets request attributes after a span starts; this hook runs
    # after that, so the URL (deployment names carry student numbers) is redacted for real.
    FastAPIInstrumentor.instrument_app(
        app,
        excluded_urls="health/.*,metrics",
        server_request_hook=lambda span, _scope: redact_span_attributes(span),
    )


def tracer():
    if trace is None:
        return None
    return trace.get_tracer("jcode.workspace")


def meter():
    if metrics is None:
        return None
    return metrics.get_meter("jcode.workspace")


def current_traceparent() -> str:
    """W3C traceparent of the active span, to hand a trace across a Job boundary."""
    if TraceContextTextMapPropagator is None:
        return ""
    carrier = {}
    TraceContextTextMapPropagator().inject(carrier)
    return carrier.get("traceparent", "")


def link_from_traceparent(traceparent: str):
    """A span link to the trace that submitted a job, or None."""
    if trace is None or not traceparent:
        return None
    context = TraceContextTextMapPropagator().extract({"traceparent": traceparent})
    span_context = trace.get_current_span(context).get_span_context()
    if not span_context.is_valid:
        return None
    return trace.Link(span_context)


def shutdown() -> None:
    for provider in reversed(_providers):
        try:
            provider.force_flush()
            provider.shutdown()
        except Exception:  # noqa: BLE001 - telemetry must never fail a job
            logging.getLogger(__name__).warning("OpenTelemetry flush failed", exc_info=True)


_instruments = {}


def _instrument(kind: str, name: str, unit: str, description: str):
    current = meter()
    if current is None:
        return None
    key = (kind, name)
    if key not in _instruments:
        _instruments[key] = getattr(current, kind)(name, unit=unit, description=description)
    return _instruments[key]


def record_student(operation: str, result: str, reports, seconds: float) -> None:
    """Metrics for one student of a workspace operation (ok, partial or failed)."""
    try:
        _instrument("create_counter", "jcode.workspace.students", "{student}",
                    "Students processed by workspace operations").add(1, {"operation": operation, "result": result})
        _instrument("create_histogram", "jcode.workspace.student.duration", "s",
                    "Time to process one student").record(seconds, {"operation": operation, "result": result})
        files = sum(report.files for report in reports)
        size = sum(report.bytes for report in reports)
        venvs = sum(len(report.excluded_virtualenvs) for report in reports)
        failed = sum(len(report.failed) for report in reports)
        attributes = {"operation": operation}
        if files:
            _instrument("create_counter", "jcode.workspace.copied.files", "{file}",
                        "Files copied into archives").add(files, attributes)
        if size:
            _instrument("create_counter", "jcode.workspace.copied", "By",
                        "Bytes copied into archives").add(size, attributes)
        if venvs:
            _instrument("create_counter", "jcode.workspace.excluded_virtualenvs", "{virtualenv}",
                        "Virtualenvs left out of archives").add(venvs, attributes)
        if failed:
            _instrument("create_counter", "jcode.workspace.failed.files", "{file}",
                        "Files that could not be copied").add(failed, attributes)
    except Exception:  # noqa: BLE001 - telemetry must never fail a job
        logging.getLogger(__name__).debug("metric record failed", exc_info=True)


def record_operation(operation: str, outcome: str, seconds: float, mode: str) -> None:
    """Metrics for a whole workspace operation run (a job, or one inline batch call)."""
    try:
        _instrument("create_histogram", "jcode.workspace.operation.duration", "s",
                    "Duration of a workspace operation run").record(
            seconds, {"operation": operation, "outcome": outcome, "mode": mode})
    except Exception:  # noqa: BLE001
        logging.getLogger(__name__).debug("metric record failed", exc_info=True)
