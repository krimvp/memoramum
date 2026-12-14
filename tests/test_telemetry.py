"""Boundary telemetry emits safe metadata and flushes optional OTLP signals."""

import json
import logging
import os
import re
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from memoramum.telemetry import (
    HTTPTelemetryMiddleware,
    _JsonFormatter,
    worker_run,
    worker_telemetry,
)


@pytest.fixture(autouse=True)
def clean_otel_environment(monkeypatch):
    for key in os.environ:
        if key.startswith("OTEL_"):
            monkeypatch.delenv(key)


def test_http_log_correlates_response_and_uses_route_template(caplog):
    app = FastAPI()
    app.add_middleware(HTTPTelemetryMiddleware, component="rest")

    @app.get("/v1/memories/{memory_id}")
    def memory(memory_id: str):
        return {"memory": "secret payload"}

    with caplog.at_level(logging.INFO), TestClient(app) as client:
        result = client.get(
            "/v1/memories/private-memory-id?subject=private-query",
            headers={
                "Authorization": "Bearer private-token",
                "X-Request-ID": "caller-secret",
            },
        )
        client.get("/unknown-private-route")

    logs = [
        json.loads(_JsonFormatter().format(record))
        for record in caplog.records
        if record.name == "memoramum.telemetry"
    ]
    assert result.status_code == 200
    assert re.fullmatch("[0-9a-f]{32}", result.headers["X-Request-ID"])
    assert logs[0]["request_id"] == result.headers["X-Request-ID"]
    assert logs[0]["route"] == "/v1/memories/{memory_id}"
    assert logs[1]["route"] is None
    assert logs[1]["status_code"] == 404
    rendered = json.dumps(logs)
    for secret in (
        "private-memory-id",
        "private-query",
        "private-token",
        "caller-secret",
        "secret payload",
        "unknown-private-route",
    ):
        assert secret not in rendered
    assert "trace_id" not in logs[0]


def test_worker_failure_and_runtime_diagnostics_exclude_exception_details(caplog):
    with caplog.at_level(logging.INFO):
        with (
            pytest.raises(RuntimeError, match="private worker failure"),
            worker_run("consolidator"),
        ):
            raise RuntimeError("private worker failure")
        try:
            raise RuntimeError("private runtime failure")
        except RuntimeError:
            logging.getLogger("mcp").exception("private runtime log %s", "private arg")

    entries = [json.loads(_JsonFormatter().format(record)) for record in caplog.records]
    assert entries[0]["event"] == "worker_run_completed"
    assert entries[0]["outcome"] == "error"
    assert re.fullmatch("[0-9a-f]{32}", entries[0]["run_id"])
    assert entries[1]["event"] == "runtime_log"
    assert "private" not in json.dumps(entries)


def test_otlp_exports_spans_and_metrics_on_shutdown(monkeypatch, caplog):
    trace = pytest.importorskip(
        "opentelemetry.proto.collector.trace.v1.trace_service_pb2"
    )
    metrics = pytest.importorskip(
        "opentelemetry.proto.collector.metrics.v1.metrics_service_pb2"
    )
    captured = []

    class Collector(BaseHTTPRequestHandler):
        def do_POST(self):
            captured.append(
                (self.path, self.rfile.read(int(self.headers["content-length"])))
            )
            self.send_response(200)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, _format, *_args):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Collector) as collector:
        thread = Thread(target=collector.serve_forever, daemon=True)
        thread.start()
        monkeypatch.setenv(
            "OTEL_EXPORTER_OTLP_ENDPOINT", f"http://127.0.0.1:{collector.server_port}"
        )
        monkeypatch.setenv("OTEL_SERVICE_NAME", "test-memoramum")
        app = FastAPI()
        app.add_middleware(HTTPTelemetryMiddleware, component="rest")

        @app.get("/v1/memories/{memory_id}")
        def memory(memory_id: str):
            raise RuntimeError("sensitive exception")

        try:
            with (
                caplog.at_level(logging.INFO),
                TestClient(app, raise_server_exceptions=False) as client,
            ):
                response = client.get(
                    "/v1/memories/private-path-id",
                    headers={
                        "traceparent": "00-11111111111111111111111111111111-2222222222222222-01",
                        "tracestate": "example=private-tracestate",
                        "baggage": "stuff=private-baggage",
                    },
                )
                assert response.status_code == 500
            with worker_telemetry() as telemetry:
                with worker_run("extraction", shared=telemetry):
                    pass
                telemetry.record_schedule({}, {"extraction": 60})
        finally:
            collector.shutdown()
            thread.join()

    spans = []
    metric_names = set()
    for path, body in captured:
        assert b"private" not in body and b"sensitive" not in body
        if path == "/v1/traces":
            request = trace.ExportTraceServiceRequest.FromString(body)
            for resource in request.resource_spans:
                assert any(
                    a.key == "service.name" and a.value.string_value == "test-memoramum"
                    for a in resource.resource.attributes
                )
                spans.extend(
                    span for scope in resource.scope_spans for span in scope.spans
                )
        elif path == "/v1/metrics":
            request = metrics.ExportMetricsServiceRequest.FromString(body)
            metric_names.update(
                metric.name
                for resource in request.resource_metrics
                for scope in resource.scope_metrics
                for metric in scope.metrics
            )

    by_name = {span.name: span for span in spans}
    server = by_name["GET /v1/memories/{memory_id}"]
    assert server.trace_id.hex() == "1" * 32
    assert server.parent_span_id.hex() == "2" * 16
    assert not server.events and not server.trace_state
    assert server.status.code == 2  # STATUS_CODE_ERROR
    assert "extraction.run" in by_name
    assert metric_names == {
        "memoramum.http.requests",
        "http.server.request.duration",
        "memoramum.worker.runs",
        "memoramum.worker.run.duration",
        "memoramum.worker.poll",
        "memoramum.worker.due",
    }
    logged = [r.telemetry for r in caplog.records if r.name == "memoramum.telemetry"]
    assert logged[0]["trace_id"] == server.trace_id.hex()
    assert logged[0]["span_id"] == server.span_id.hex()
