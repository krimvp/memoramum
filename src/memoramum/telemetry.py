"""Operational telemetry at the HTTP and worker boundaries (ADR-0021)."""

from __future__ import annotations

import asyncio
import atexit
import json
import logging
import os
import queue
import time
from contextlib import contextmanager, nullcontext
from datetime import UTC, datetime
from logging.handlers import QueueHandler, QueueListener
from uuid import uuid4

log = logging.getLogger(__name__)
log.addHandler(logging.NullHandler())
_REQUEST_ID = b"x-request-id"
_METHODS = frozenset(
    {"CONNECT", "DELETE", "GET", "HEAD", "OPTIONS", "PATCH", "POST", "PUT", "TRACE"}
)
_listener: QueueListener | None = None


class _JsonFormatter(logging.Formatter):
    def format(self, record):
        event = {
            "timestamp": datetime.fromtimestamp(record.created, UTC).isoformat(
                timespec="milliseconds"
            ),
            "level": record.levelname,
        }
        if record.name == log.name:
            event.update(getattr(record, "telemetry", {}))
        if "event" not in event:
            # Runtime diagnostics may interpolate payloads, endpoints or tracebacks.
            event.update(event="runtime_log", source=record.name.partition(".")[0])
        return json.dumps(event, separators=(",", ":"))


class _LogQueue(QueueHandler):
    def prepare(self, record):
        # Queue only the formatted, sanitized line.
        return logging.LogRecord(
            record.name, record.levelno, "", 0, self.format(record), (), None
        )

    def enqueue(self, record):
        try:
            super().enqueue(record)
        except queue.Full:
            pass

    def handleError(self, record):
        # The default diagnostic prints this original, unredacted record.
        pass


class _LogListener(QueueListener):
    def enqueue_sentinel(self):
        self.queue.put(self._sentinel)


def configure_logging() -> None:
    """Set up bounded, asynchronous stderr logging for the reference entry points."""
    global _listener
    if _listener is not None:
        return
    records = queue.Queue(maxsize=2048)
    handler = _LogQueue(records)
    handler.setFormatter(_JsonFormatter())
    stream = logging.StreamHandler()
    _listener = _LogListener(records, stream)
    _listener.start()
    atexit.register(_listener.stop)
    for name in (
        "memoramum",
        "mcp",
        "psycopg",
        "opentelemetry",
        "uvicorn",
        "uvicorn.error",
        "uvicorn.access",
    ):
        logger = logging.getLogger(name)
        logger.handlers = [handler]
        logger.setLevel(logging.INFO)
        logger.propagate = False


def _event(name: str, *, level: int = logging.INFO, **fields) -> None:
    log.log(level, name, extra={"telemetry": {"event": name, **fields}})


def worker_failure(component: str, error: Exception) -> None:
    """Include failures before a run starts, such as a lost database session."""
    _event(
        "worker_pass_failed",
        level=logging.ERROR,
        component=component,
        error_type=type(error).__name__,
    )


def _otlp_enabled(signal: str) -> bool:
    selection = os.getenv(f"OTEL_{signal}_EXPORTER", "").lower()
    if selection == "otlp":
        return True
    if selection:
        return False
    return bool(
        os.getenv(f"OTEL_EXPORTER_OTLP_{signal}_ENDPOINT")
        or os.getenv("OTEL_EXPORTER_OTLP_ENDPOINT")
    )


def _protocol(signal: str) -> str:
    return (
        os.getenv(f"OTEL_EXPORTER_OTLP_{signal}_PROTOCOL")
        or os.getenv("OTEL_EXPORTER_OTLP_PROTOCOL")
        or "http/protobuf"
    )


def _http_otlp_enabled(signal: str, component: str) -> bool:
    if not _otlp_enabled(signal):
        return False
    if _protocol(signal) == "http/protobuf":
        return True
    _event(
        "telemetry_unsupported_protocol",
        level=logging.WARNING,
        component=component,
        signal=signal.lower(),
    )
    return False


class _Telemetry:
    def __init__(self):
        self.trace_provider = self.meter_provider = None
        self.tracer = self.propagator = None
        self.http_count = self.http_duration = self.run_count = self.run_duration = None
        self.worker_deadline = self.worker_poll = None

    @classmethod
    def start(cls, component: str):
        telemetry = cls()
        if os.getenv("OTEL_SDK_DISABLED", "").lower() == "true":
            return telemetry
        traces = _http_otlp_enabled("TRACES", component)
        metrics = _http_otlp_enabled("METRICS", component)
        if not (traces or metrics):
            return telemetry
        try:
            telemetry._configure(traces, metrics, component)
        except Exception:  # noqa: BLE001 - optional telemetry must not prevent service startup.
            telemetry.close(component)
            _event(
                "telemetry_initialization_failed",
                level=logging.WARNING,
                component=component,
            )
            return cls()
        return telemetry

    def _configure(self, traces: bool, metrics: bool, component: str) -> None:
        from opentelemetry.sdk.resources import Resource

        resource = Resource.create()
        if (
            resource.attributes.get("service.name", "unknown_service")
            == "unknown_service"
        ):
            resource = resource.merge(Resource({"service.name": "memoramum"}))
        if traces:
            from opentelemetry.exporter.otlp.proto.http.trace_exporter import (
                OTLPSpanExporter,
            )
            from opentelemetry.sdk.trace import TracerProvider
            from opentelemetry.sdk.trace.export import BatchSpanProcessor
            from opentelemetry.trace.propagation.tracecontext import (
                TraceContextTextMapPropagator,
            )

            self.trace_provider = TracerProvider(
                resource=resource, shutdown_on_exit=False
            )
            self.trace_provider.add_span_processor(
                BatchSpanProcessor(OTLPSpanExporter())
            )
            self.tracer = self.trace_provider.get_tracer("memoramum")
            self.propagator = TraceContextTextMapPropagator()
        if metrics:
            from opentelemetry.exporter.otlp.proto.http.metric_exporter import (
                OTLPMetricExporter,
            )
            from opentelemetry.sdk.metrics import MeterProvider
            from opentelemetry.sdk.metrics.export import PeriodicExportingMetricReader

            reader = PeriodicExportingMetricReader(OTLPMetricExporter())
            self.meter_provider = MeterProvider(
                resource=resource, metric_readers=[reader], shutdown_on_exit=False
            )
            meter = self.meter_provider.get_meter("memoramum")
            if component in {"rest", "mcp"}:
                self.http_count = meter.create_counter("memoramum.http.requests")
                self.http_duration = meter.create_histogram(
                    "http.server.request.duration",
                    unit="s",
                    explicit_bucket_boundaries_advisory=(
                        0.005,
                        0.01,
                        0.025,
                        0.05,
                        0.075,
                        0.1,
                        0.2,
                        0.3,
                        0.5,
                        1,
                        2,
                        5,
                        10,
                        30,
                        60,
                    ),
                )
            else:
                self.run_count = meter.create_counter("memoramum.worker.runs")
                self.run_duration = meter.create_histogram(
                    "memoramum.worker.run.duration", unit="s"
                )

                if component == "worker":
                    self.worker_deadline = meter.create_gauge(
                        "memoramum.worker.due", unit="s"
                    )
                    self.worker_poll = meter.create_gauge(
                        "memoramum.worker.poll", unit="s"
                    )

    def record_schedule(self, last_success, intervals):
        if self.worker_poll is not None:
            self.worker_poll.set(time.time())
            for job, interval in intervals.items():
                success = last_success.get(job)
                self.worker_deadline.set(
                    success.timestamp() + interval if success else 0,
                    {"memoramum.component": job},
                )

    def close(self, component: str) -> None:
        for provider in (self.trace_provider, self.meter_provider):
            if provider is not None:
                try:
                    provider.shutdown()
                except Exception:  # noqa: BLE001 - report failure without exposing collector details.
                    _event(
                        "telemetry_shutdown_failed",
                        level=logging.WARNING,
                        component=component,
                    )

    def span(self, name: str, *, headers=None):
        if self.tracer is None:
            return nullcontext()
        from opentelemetry.trace import SpanKind

        context = None
        kind = SpanKind.INTERNAL
        if headers is not None:
            kind = SpanKind.SERVER
            traceparents = [value for key, value in headers if key == b"traceparent"]
            if len(traceparents) == 1:
                context = self.propagator.extract(
                    {"traceparent": traceparents[0].decode("latin-1")}
                )
        return self.tracer.start_as_current_span(
            name,
            context=context,
            kind=kind,
            record_exception=False,
            set_status_on_exception=False,
        )


def _span_fields(span, *, name: str, attributes: dict, error: bool) -> dict:
    if span is None:
        return {}
    from opentelemetry.trace import StatusCode

    span.update_name(name)
    span.set_attributes(attributes)
    if error:
        span.set_status(StatusCode.ERROR)
    context = span.get_span_context()
    if not context.is_valid:
        return {}
    return {
        "trace_id": f"{context.trace_id:032x}",
        "span_id": f"{context.span_id:016x}",
    }


class HTTPTelemetryMiddleware:
    def __init__(self, app, *, component: str):
        self.app = app
        self.component = component
        self.telemetry = _Telemetry()

    async def __call__(self, scope, receive, send):
        if scope["type"] == "lifespan":
            return await self._lifespan(scope, receive, send)
        if scope["type"] != "http":
            return await self.app(scope, receive, send)

        request_id = uuid4().hex
        scope.setdefault("state", {})["request_id"] = request_id
        method = scope.get("method")
        if method not in _METHODS:
            method = "_OTHER"
        start = time.perf_counter()
        status = None
        outcome = "ok"

        async def send_with_request_id(message):
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
                headers = [
                    (key, value)
                    for key, value in message.get("headers", [])
                    if key.lower() != _REQUEST_ID
                ]
                message = {
                    **message,
                    "headers": [*headers, (_REQUEST_ID, request_id.encode("ascii"))],
                }
            await send(message)

        with self.telemetry.span(method, headers=scope.get("headers", ())) as span:
            try:
                await self.app(scope, receive, send_with_request_id)
            except asyncio.CancelledError:
                outcome = "cancelled"
                raise
            except BaseException:
                outcome = "error"
                if status is None:
                    status = 500
                raise
            finally:
                if outcome == "ok" and (status is None or status >= 500):
                    outcome = "error"
                self._record(scope, span, start, request_id, method, status, outcome)

    async def _lifespan(self, scope, receive, send):
        self.telemetry = await asyncio.to_thread(_Telemetry.start, self.component)
        closing = False

        async def close():
            nonlocal closing
            if not closing:
                closing = True
                await asyncio.to_thread(self.telemetry.close, self.component)

        async def send_with_flush(message):
            if message["type"] in {
                "lifespan.shutdown.complete",
                "lifespan.shutdown.failed",
                "lifespan.startup.failed",
            }:
                await close()
            await send(message)

        try:
            return await self.app(scope, receive, send_with_flush)
        finally:
            await close()

    def _record(self, scope, span, start, request_id, method, status, outcome):
        matched = (
            getattr(scope.get("route"), "path", None)
            if self.component == "rest"
            else None
        )
        if self.component == "mcp" and scope.get("path") == "/mcp":
            matched = "/mcp"
        attributes = {
            "memoramum.component": self.component,
            "http.request.method": method,
            "memoramum.outcome": outcome,
        }
        if matched is not None:
            attributes["http.route"] = matched
        if status is not None:
            attributes["http.response.status_code"] = status
        name = f"{method} {matched}" if matched else method
        elapsed = time.perf_counter() - start
        correlation = _span_fields(
            span, name=name, attributes=attributes, error=outcome == "error"
        )
        if self.telemetry.http_count is not None:
            self.telemetry.http_count.add(1, attributes)
            self.telemetry.http_duration.record(elapsed, attributes)
        _event(
            "http_request_completed",
            level=logging.ERROR if outcome == "error" else logging.INFO,
            component=self.component,
            request_id=request_id,
            method=method,
            route=matched,
            status_code=status,
            duration_ms=round(elapsed * 1000, 3),
            outcome=outcome,
            **correlation,
        )


@contextmanager
def worker_telemetry():
    """Keep cumulative counters and one exporter alive across scheduled passes."""
    telemetry = _Telemetry.start("worker")
    try:
        yield telemetry
    finally:
        telemetry.close("worker")


@contextmanager
def worker_run(component: str, *, shared=None):
    telemetry = shared or _Telemetry.start(component)
    name = f"{component}.run"
    run_id = uuid4().hex
    start = time.perf_counter()
    outcome = "ok"
    try:
        with telemetry.span(name) as span:
            try:
                yield
            except BaseException:
                outcome = "error"
                raise
            finally:
                elapsed = time.perf_counter() - start
                attributes = {
                    "memoramum.component": component,
                    "memoramum.outcome": outcome,
                }
                correlation = _span_fields(
                    span, name=name, attributes=attributes, error=outcome == "error"
                )
                if telemetry.run_count is not None:
                    telemetry.run_count.add(1, attributes)
                    telemetry.run_duration.record(elapsed, attributes)
                _event(
                    "worker_run_completed",
                    level=logging.ERROR if outcome == "error" else logging.INFO,
                    component=component,
                    run_id=run_id,
                    duration_ms=round(elapsed * 1000, 3),
                    outcome=outcome,
                    **correlation,
                )
    finally:
        if shared is None:
            telemetry.close(component)
