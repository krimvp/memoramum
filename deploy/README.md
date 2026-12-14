# Deploy Memoramum

See the [hosting review](REVIEW.md) for the risks addressed, regression coverage and rollout criteria.

## Run the local stack

Install Make, Python 3 and Docker Engine or Docker Desktop with a recent Compose v2 plugin. Run these
commands from the repository root.

```sh
make setup
make up
make smoke
```

`make setup` creates local credentials on first use and preserves existing ones.
`make up` and `make db` also run setup. The PostgreSQL volume persists across
`make down`. Keep the credentials with the volume, especially the key for verifying
erasure attestations. The volume name is `pgdata-v2`. If you ran the earlier
database-only Compose file, its `pgdata` volume remains available for a logical
backup and restore into the new database.

| Service | Host address or execution |
| --- | --- |
| REST | `http://127.0.0.1:8385` |
| Streamable HTTP MCP | `http://127.0.0.1:8386/mcp` |
| PostgreSQL with pgvector and pg_trgm | `127.0.0.1:5432` |
| Migrations | One-shot service, runs after Postgres is healthy |
| Extraction, consolidation and optional retention | Scheduled worker with no published port |
| OpenTelemetry collector | Optional telemetry profile, internal network only |
| Prometheus | `http://127.0.0.1:9090` with telemetry enabled |
| Grafana | `http://127.0.0.1:3000` with telemetry enabled |

Export `MEMORAMUM_API_PORT`, `MEMORAMUM_MCP_PORT`, or `MEMORAMUM_POSTGRES_PORT`
before running Make to override a host port. Use the same values for smoke checks
and host commands. The Compose services use production authentication and a
generated `system:local-admin` token for REST and a separate
`agent:local` token for MCP. The worker schedules extraction, consolidation and any enabled retention pass.
Production mode defaults to lexical retrieval and disables background extraction
until an [extractor](models.md) is configured. The smoke check verifies both probes,
REST authentication and input validation, legacy MCP initialization, modern discovery and the tool catalog.
Set `MEMORAMUM_EXTRACT_INTERVAL_SECONDS` or `MEMORAMUM_CONSOLIDATE_INTERVAL_SECONDS`
to override the worker intervals of 60 seconds and 24 hours.

For local development with Python 3.11+, use `make db`, `make venv` and
`make test`. Use `make check` after `make venv` to build and start the entire
stack, probe both facades, verify worker completion and run the integration suite. Stop it with `make down`. The
generated test role owns the dedicated `memoramum_test` database so pytest
can create a private schema per run. Set `MEMORAMUM_TEST_DATABASE_URL` to run
against another dedicated, disposable database with a name ending in `_test`.

### Scheduled checks and upgrades

Apply migration 0014 with the schema owner and refresh runtime grants before
starting the new image. This migration adds the model reflection checkpoint
and rebuilds a partial index on pending confirmations. Allow a maintenance
window for that index on large tables. Update Python environments with
`make venv` and rebuild existing images.

| Job | Default interval | What a successful pass means |
| --- | --- | --- |
| Extraction | 60 seconds | Due scopes processed, or extraction disabled and backlog preserved. |
| Consolidation | 24 hours | Maintenance phases completed, including TTL and hygiene. [Model reflection](models.md) runs only on changed batches. |
| Retention | 300 seconds when enabled | One bounded batch per configured [retention rule](privacy.md). Both rules default to disabled. |

The schedule uses elapsed time from the last successful completion. The
worker checks the database before each pass. It sleeps at most 30 seconds
between rounds, plus time spent on active jobs. A failed job stays due.
Run `docker compose exec -T worker python - < deploy/check-worker.py` to
verify a recent success for every enabled job. Check backlog age separately.
Allow active work to drain during shutdown.

The GitHub verification workflow runs on pushes, on demand and on Mondays
at 03:37 UTC. The scheduled run rebuilds the stack, verifies all three jobs
with disposable data, tests both MCP generations, checks telemetry, exercises
recovery and scans the image. It has read-only repository permissions and
does not deploy or connect to a hosted database.

### MCP routing

Use the existing `/mcp` path. Forward `Authorization`, the `X-Memoramum-*`
flow headers, `MCP-Protocol-Version`, `MCP-Method` and `MCP-Name` unchanged.
The 2026-07-28 SDK sends the protocol and client details in `params._meta`
and uses `server/discover` without a session handshake. A mismatch between
routing headers and the message fails before tool execution. Legacy clients
continue to use `initialize`. Keep discovery authenticated and avoid shared
HTTP caches. See [the tool contract](../docs/04-agent-interface.md).

### Bootstrap the first organization

On an empty database, use the system credential to create the organization and
give an authenticated org administrator the `owner` relation. The default org
scope is `org:acme`. Set `MEMORAMUM_ORG_SCOPE` consistently across deployment
processes if you choose another ID. The principal must also have a token in the
API token file to use the API.

```sh
ADMIN_TOKEN=$(cut -d= -f2- .local-secrets/api-tokens)
base="http://127.0.0.1:${MEMORAMUM_API_PORT:-8385}"
curl --fail-with-body --json '{"id":"org:acme","family":"org"}' \
  -K - "$base/v1/scopes" <<EOF_CURL
header = "Authorization: Bearer $ADMIN_TOKEN"
EOF_CURL
curl --fail-with-body --json '{"relation":"owner","principal":"user:admin"}' \
  -K - "$base/v1/scopes/org:acme/relations" <<EOF_CURL
header = "Authorization: Bearer $ADMIN_TOKEN"
EOF_CURL
unset ADMIN_TOKEN
```

The example reads the token from the freshly generated file, which contains one
entry. Register the administrator's own token and recreate the facades to load
the updated file. Then use the administrator to configure surface, agent, and
container scopes, memberships, and learning policy. Enroll `agent:local` only
in the scopes the MCP client needs. See [doc 04](../docs/04-agent-interface.md)
for REST operations and payloads.

### Enable local telemetry

Run `make monitoring` to start the collector, Prometheus and Grafana with the
application. It probes the services and checks exported metrics, [dashboard](monitoring/dashboards/overview.json)
queries and [alert rules](monitoring/alerts.yml). Open Grafana on port 3000
for the Memoramum dashboard. Local anonymous viewer access is for loopback only.
Set `MEMORAMUM_PROMETHEUS_PORT` and `MEMORAMUM_GRAFANA_PORT` to move those ports.

The collector receives OTLP over HTTP/protobuf. Production needs a durable trace
backend, restricted dashboard access and a notification route for the rules.
The local profile has no paging receiver. Investigate collector health before
assuming that missing metrics indicate a service outage. For overdue workers
inspect `worker_schedule`, database connectivity, job errors and model latency.
For slow context requests compare pool waits, query plans and model response time.

### Validate a release

| Command | Prerequisite and scope |
| --- | --- |
| `make check` | After `make venv`, build Compose, probe both facades and the worker, and run integration tests. |
| `make scan` | After building the image, fail on fixable high or critical OS and dependency findings. Rebuild with `docker compose build --pull --no-cache migrate` to refresh base packages. |
| `make helm-check` | With Helm 3 installed, lint and render [deployment profiles](helm/README.md). |
| `make benchmark` | Use a disposable test database for [retrieval and concurrency checks](benchmark/README.md). |
| `make drill` | Run as a non-root user on Linux with PostgreSQL 16 binaries on PATH, pgvector and pg_trgm. Start a temporary primary and standby, promote, reconnect and rehearse isolated restore. Expected connection failures appear during switchover. |

## Host the runtime image

Use the same runtime image for the migration job, REST facade, remote MCP facade,
and worker. Set `MEMORAMUM_ENV=production` for every process. For Kubernetes
follow the [Helm guide](helm/README.md). Set a unique `MEMORAMUM_ORG_SCOPE`
before the first production migration. Migration 0013 binds the database to
this ID. A conflicting binding or existing organization stops migration.
Use the same ID for restores and upgrades. A mismatched release cannot become
ready or run scheduled work.

| Process | Command | Runtime configuration |
| --- | --- | --- |
| Migrate | `memoramum-migrate` | Schema-owner database URL |
| REST | `memoramum-api` | Runtime database URL, HTTP identity configuration, `MEMORAMUM_API_HOST=0.0.0.0` |
| MCP | `memoramum-mcp` | Runtime database URL, HTTP identity configuration, `MEMORAMUM_MCP_TRANSPORT=http`, `MEMORAMUM_MCP_HOST=0.0.0.0`, `MEMORAMUM_MCP_ALLOWED_HOSTS` |
| Worker | `memoramum-worker` | Runtime database URL, at least 60 seconds for graceful termination |

1. Provision PostgreSQL 16 on a private network. Enable pgvector and pg_trgm
   before migration. Use managed PostgreSQL TLS verification (for example
   `sslmode=verify-full` with the trusted CA) and separate database roles for
   platform administration, schema ownership, and runtime access. Set Postgres
   to UTC.
2. Mount secrets readable by UID 10001. Configure
   `MEMORAMUM_DATABASE_URL_FILE` for each process,
   `MEMORAMUM_ATTESTATION_KEY_FILE` with the same stable signing key throughout
   the deployment, and [issuer-signed identity](identity.md) for the facades.
   Alternatively configure static credentials with `MEMORAMUM_API_TOKENS_FILE`.
   Use a secret manager for distribution. Each static bearer file contains
   comma-separated `principal=token` entries. Give MCP its own agent credentials
   without exposing REST administration credentials. Generate distinct high-entropy
   credentials for service accounts, agents, and people, and retain access to
   the signing keys needed to verify previously issued attestations.
3. Take a recovery snapshot and drain old writers, including scheduled jobs.
   Run one migration job before rolling out the other processes. Do not mix
   pre-upgrade writers with the new schema. They cannot maintain the source
   restrictions or extraction receipts introduced by migrations 0010 and 0011.
   Apply the relevant runtime grants after schema changes. The example grants
   give the app schema usage, DML, and sequence access, and limit
   `memory_events` and `privacy_retention_receipts` to append/read operations.
   The runtime has read-only access to `schema_migrations` and `deployment_identity`.
   The local grants are in [grant-runtime.py](grant-runtime.py).
4. Terminate TLS at the ingress and forward the authorization header. Restrict
   the MCP Host allowlist to your public hostname and the port forms the proxy
   actually forwards. Keep `/mcp` streaming enabled with proxy buffering
   disabled and timeouts suitable for streaming responses. Cap request sizes,
   request rates and concurrent streams. Remove untrusted forwarded headers and
   exclude bodies, query strings and credentials from ingress logs. Give only the
   required agent/user pairs access to delegation through
   `MEMORAMUM_DELEGATIONS`, for example `agent:sage=user:dana`.
5. Use `/livez` for process liveness and `/readyz` for routing readiness on each
   facade. Restrict probe access at the ingress as appropriate. For the worker,
   monitor all enabled jobs and alert on missed
   cycles or repeated failures.
6. Back up the database and rehearse a restore before rollout. Retain the
   previous image and keep a rollback plan that accounts for schema changes.
   See [doc 07](../docs/07-operations.md) for operational signals.

### Operating limits and recovery

- Use a separate database, token audience and credential set per organization.
  Rotate static tokens by restarting the facades. With issuer-signed tokens
  distribute verification keys and revocations to every replica.
- Budget `MEMORAMUM_DB_POOL_SIZE` connections per API, MCP or worker process
  (default 10, range 2–200). Each pool waits up to five seconds and limits
  the queue to four times the pool size. Allow one additional
  dedicated connection per running job and headroom for migration and operators.
  Workers need direct PostgreSQL or session pooling for advisory locks. A
  transaction pooler can release a lock's session between job statements.
- Check `SELECT name, last_success_at FROM worker_schedule` against the
  configured intervals. A disabled extractor completes a pass without draining
  the backlog. The hosted defaults leave embeddings, extraction and reflection
  off. Review [provider inputs](models.md) and validate [PII and retention](privacy.md)
  before onboarding data. Raw and pending copy age limits default to disabled. Enabling
  the optional System One judge sends candidate pairs to a remote provider.
  Review egress, retention, cost and latency before enabling it.
- Follow the [isolated restore rehearsal](recovery/README.md). Restore role grants, compatible
  signing keys and the matching image. Replay erasure obligations that postdate
  the snapshot before resuming traffic. Run readiness and authenticated smoke
  checks, then resume workers. The migration ledger has no automatic down path.
  Keep older event logs protected as they can contain historical free text.
- Build a versioned release from `Dockerfile`, scan and publish it in your own
  registry, then deploy the same immutable digest for every entry point. The
  Python 3.12 runtime dependency lock includes the OTLP exporters. Regenerate
  hashes with `uv pip compile pyproject.toml --extra otel --python-version 3.12 --generate-hashes -o requirements.lock`
  and review the diff before upgrading dependencies.

The example Compose configuration is for a trusted local machine. Use your
platform's ingress, secret management, network policy, backups, and monitoring
when hosting the runtime image.
