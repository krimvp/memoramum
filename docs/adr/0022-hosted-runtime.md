# ADR-0022 — Run migrations and scheduled work outside the HTTP processes

**Status:** accepted · **Context docs:** [07](../07-operations.md)

## Decision

Package REST, streamable HTTP MCP, the migrator and the worker in one image with
four entry points. Run one schema-owner job before starting the runtime role.
Serialize migration transactions with a Postgres advisory lock, including the
initial creation of the ledger. Probe each facade separately. Liveness measures
the process, readiness checks the writable database, migrations, extensions and
selected runtime privileges.

The worker polls the extraction and consolidation schedules in sequence. Each
job takes its own session advisory lock on a dedicated connection, checks its
last successful completion, and records the next success only after the pass
returns. The one-shot commands ignore the interval and take the same lock.
Database time and the shared schedule survive restarts. On termination, finish
the current job and stop scheduling.

## Alternatives considered

- In-process timers multiply scheduled work with each HTTP replica.
- Platform cron can run the one-shot commands, but requires coordinating
  schedules and retry settings outside the local stack.
- A separate queue adds infrastructure and another durable state boundary.

## Why separate processes win here

Requests and jobs have independent shutdown and scaling needs. Postgres already
owns the work and can serialize concurrent attempts. A single release image
keeps the migration set and each entry point on the same contract.

## Costs accepted

The worker needs session affinity to Postgres. A lost session releases its lock,
and a crash after a partial pass can replay work. This is at-least-once scheduling.
Extraction commits its effects per scope ([ADR-0023](0023-atomic-extraction-receipts.md)).
Keep model timeouts and batch sizes bounded and monitor overdue passes. Production
defaults to lexical and literal retrieval, exact matching, and disabled extraction
and reflection until approved providers are available.
