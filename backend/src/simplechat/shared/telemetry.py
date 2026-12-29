"""Only structured, low-cardinality data. Never forward arbitrary logs, URLs or exceptions."""

import os
import time
from collections.abc import Iterator
from contextlib import contextmanager

from opentelemetry import trace
from opentelemetry.context import Context
from opentelemetry.logs import Logger, SeverityNumber
from opentelemetry.metrics import Meter, NoOpMeterProvider
from opentelemetry.trace import Link, Span, SpanKind, StatusCode, Tracer
from opentelemetry.trace.propagation.tracecontext import TraceContextTextMapPropagator
from opentelemetry.util.types import Attributes

_propagator = TraceContextTextMapPropagator()
tracer: Tracer = trace.NoOpTracer()
_logger: Logger | None = None


class Instruments:
    def __init__(self, meter: Meter) -> None:
        self.http = meter.create_histogram(
            "simplechat.http.duration",
            unit="s",
            explicit_bucket_boundaries_advisory=(
                0.005,
                0.01,
                0.025,
                0.05,
                0.1,
                0.2,
                0.3,
                0.5,
                1,
                2,
                3,
                5,
                10,
            ),
        )
        self.up = meter.create_gauge("simplechat.service.up")
        self.pending = meter.create_gauge("simplechat.outbox.pending")
        self.oldest = meter.create_gauge("simplechat.outbox.oldest", unit="s")
        self.queue_checks = meter.create_counter("simplechat.queue.checks")
        self.queue_wakes = meter.create_counter("simplechat.queue.wakes")
        self.consumer_polls = meter.create_counter("simplechat.consumer.polls")
        self.queue_wait = meter.create_histogram(
            "simplechat.queue.wait",
            unit="s",
            explicit_bucket_boundaries_advisory=(0.01, 0.05, 0.1, 0.25, 0.5, 1, 2, 5, 10, 30, 60),
        )
        self.push_ready = meter.create_gauge("simplechat.push.ready")
        self.push_oldest = meter.create_gauge("simplechat.push.oldest", unit="s")
        self.push_attempt = meter.create_histogram(
            "simplechat.push.attempt.duration",
            unit="s",
            explicit_bucket_boundaries_advisory=(0.01, 0.05, 0.1, 0.25, 0.5, 1, 2, 5, 10, 20),
        )
        self.events = meter.create_counter("simplechat.events")
        self.failures = meter.create_counter("simplechat.failures")
        self.dead_letters = meter.create_counter("simplechat.dead.letters")
        self.retries = meter.create_counter("simplechat.retries")
        self.connections = meter.create_up_down_counter("simplechat.websockets")
        self.sent = meter.create_counter("simplechat.websocket.sent")
        self.typing = meter.create_counter("simplechat.typing")
        self.typing_check = meter.create_histogram("simplechat.typing.check", unit="s")
        self.calls = meter.create_counter("simplechat.calls")
        self.group_room = meter.create_gauge("simplechat.group.rooms")
        self.group_participants = meter.create_gauge("simplechat.group.participants")
        self.group_admissions = meter.create_counter("simplechat.group.admissions")
        self.group_reconcile = meter.create_counter("simplechat.group.reconcile")
        self.group_revoke = meter.create_histogram("simplechat.group.revoke", unit="s")
        self.web_invites = meter.create_counter("simplechat.call.web.invites")
        self.web_invite_delay = meter.create_histogram(
            "simplechat.call.web.acceptance",
            unit="s",
            explicit_bucket_boundaries_advisory=(0.5, 1, 1.5, 2, 2.5, 3, 5, 10, 15, 30),
        )
        self.call_connect = meter.create_histogram("simplechat.call.connect.duration", unit="s")
        self.video_frame = meter.create_histogram("simplechat.call.video.first_frame", unit="s")
        self.camera_changes = meter.create_counter("simplechat.call.video.transitions")


metrics = Instruments(NoOpMeterProvider().get_meter("simplechat"))


@contextmanager
def exporting(service: str) -> Iterator[None]:
    from opentelemetry.exporter.otlp.proto.http.log_exporter import OTLPLogExporter
    from opentelemetry.exporter.otlp.proto.http.metric_exporter import OTLPMetricExporter
    from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
    from opentelemetry.sdk.logs import LoggerProvider
    from opentelemetry.sdk.logs.export import BatchLogRecordProcessor
    from opentelemetry.sdk.metrics import MeterProvider
    from opentelemetry.sdk.metrics.export import PeriodicExportingMetricReader
    from opentelemetry.sdk.resources import Resource
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import BatchSpanProcessor
    from opentelemetry.sdk.trace.sampling import ParentBased, TraceIdRatioBased

    # Each service has one process. Keep providers private and release all exporter threads.
    global tracer, metrics, _logger
    resource = Resource.create({"service.name": service, "service.namespace": "simplechat"})
    ratio = float(os.getenv("OTEL_TRACES_SAMPLER_ARG", "1"))
    traces = TracerProvider(resource=resource, sampler=ParentBased(TraceIdRatioBased(ratio)))
    traces.add_span_processor(
        BatchSpanProcessor(OTLPSpanExporter(timeout=2), schedule_delay_millis=1000)
    )
    logs = LoggerProvider(resource=resource)
    logs.add_log_record_processor(
        BatchLogRecordProcessor(OTLPLogExporter(timeout=2), schedule_delay_millis=1000)
    )
    meters = MeterProvider(
        resource=resource,
        metric_readers=[
            PeriodicExportingMetricReader(
                OTLPMetricExporter(timeout=2), export_interval_millis=5000
            )
        ],
    )
    tracer = traces.get_tracer("simplechat")
    metrics = Instruments(meters.get_meter("simplechat"))
    _logger = logs.get_logger("simplechat")
    try:
        log("service.started")
        yield
    finally:
        log("service.stopped")
        _logger = None
        metrics = Instruments(NoOpMeterProvider().get_meter("simplechat"))
        tracer = trace.NoOpTracer()
        meters.shutdown()
        logs.shutdown()
        traces.shutdown()


def log(name: str, attributes: Attributes = None, *, failed: bool = False) -> None:
    if _logger is not None:
        level = SeverityNumber.ERROR if failed else SeverityNumber.INFO
        _logger.emit(
            timestamp=time.time_ns(),
            body=name,
            severity_number=level,
            severity_text=level.name,
            attributes=attributes,
        )


def failure(component: str, error: BaseException) -> None:
    labels = {"component": component, "error.type": type(error).__name__}
    metrics.failures.add(1, labels)
    log("operation.failed", labels, failed=True)


def headers() -> dict[str, str]:
    carrier: dict[str, str] = {}
    _propagator.inject(carrier)
    # No baggage, tracestate or custom keys may cross a transport.
    return {"traceparent": carrier["traceparent"]} if "traceparent" in carrier else {}


def parent() -> str | None:
    return headers().get("traceparent")


def extract(value: str | None) -> Context:
    if not value or len(value) != 55:
        return Context()
    return _propagator.extract({"traceparent": value}, context=Context())


@contextmanager
def span(
    name: str,
    kind: SpanKind = SpanKind.INTERNAL,
    *,
    source: str | None = None,
    linked: bool = False,
    attributes: Attributes = None,
) -> Iterator[Span]:
    context = extract(source) if source is not None else None
    origin = trace.get_current_span(context).get_span_context()
    links = [Link(origin)] if linked and origin.is_valid else []
    # Automatic exception reporting can include raw HTTP input, SQL parameters or file names.
    with tracer.start_as_current_span(
        name,
        kind=kind,
        context=context,
        attributes=attributes,
        links=links,
        record_exception=False,
        set_status_on_exception=False,
    ) as current:
        try:
            yield current
        except Exception as error:
            current.set_attribute("error.type", type(error).__name__)
            current.set_status(StatusCode.ERROR)
            raise
