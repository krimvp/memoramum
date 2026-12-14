# ADR-0021 — Instrument service boundaries with OpenTelemetry

**Status:** accepted · **Context docs:** [07](../07-operations.md), [06](../06-audit-privacy-security.md)

## Decision

The REST and remote MCP facades emit a structured completion log for each HTTP request.
The consolidator and extraction CLI entry points emit a completion log for each run.
Each HTTP response uses a service-generated `X-Request-ID` that also appears in the
completion log. Worker completion logs carry a generated run ID. The reference entry
points write JSON logs to stderr through a bounded queue and disable Uvicorn access logs.

Operators installing the `otel` extra can enable OpenTelemetry traces and metrics with
an OTLP HTTP/protobuf endpoint. The SDK exports one server span per HTTP request and
one internal span per worker run. It records counts and duration histograms by bounded
operation dimensions. The HTTP spans accept W3C `traceparent` and include the trace and
span identifiers in correlated logs. The instrumentation excludes baggage, tracestate,
request and response content, query strings, credentials, exception details, and concrete
path or resource identifiers. Where the facade resolves a route, telemetry uses its
registered template. The SDK batches spans and periodically exports metrics in the
background, with a final export at graceful HTTP shutdown and worker exit.

The transactional audit events of [doc 06](../06-audit-privacy-security.md) and the
store-derived metrics of [ADR-0008](0008-metrics-from-the-store.md) remain the sources for
queries about memory delivery, policy decisions, and lifecycle outcomes.

## Alternatives considered

- **Install generic framework auto-instrumentation.** Its broader span coverage and
  configurable request capture would need consistent guardrails across FastAPI, the MCP
  SDK, database clients, and external model adapters.
- **Publish business metrics directly from process counters.** A process can crash or
  retry independently of the committed events. Store queries already provide snapshots
  over those events.

## Why boundary instrumentation wins here

Operators can investigate request failure rates, tail latency, and unsuccessful worker
runs without exporting memory content or converting principal, scope, or memory IDs into
metric dimensions. Common telemetry settings and W3C trace context integrate with
existing collectors and upstream services.

## Costs accepted

The spans provide boundary timing. They do not break down latency by SQL statement,
model call, or MCP tool. Telemetry uses an in-memory queue and is best effort. A blocked
sink can drop diagnostics and a forced process exit can lose buffered data. Installing
and operating the collector is a deployment decision.
