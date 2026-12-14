# Deploy Memoramum with Helm

The chart runs REST, Streamable HTTP MCP and the scheduled worker in separate
Deployments. REST and MCP use ClusterIP Services. The worker has no Service.
Kubernetes 1.25 or newer and Helm 3 are required.

## Provision the database and credentials

Use a dedicated PostgreSQL 16 database per organization on a private
network. Ask the database administrator to enable pgvector and pg_trgm in
that database before installing. Provision a schema-owner login and a
separate unprivileged runtime login. Use `public` as the application schema
and set both roles' search paths accordingly. Restrict creation privileges in
`public` to trusted schema owners. Use direct database connections or a session
pooler for the worker so PostgreSQL session advisory locks remain effective.

Provide existing Kubernetes Secrets in the release namespace. Use separate
runtime and migration Secrets and restrict read access to them through RBAC.
Set `sslmode=verify-full` in both connection URLs. For a private CA, set
`database.caSecret.name` and supply its public certificate in the configured
key. The chart mounts it and sets `PGSSLROOTCERT`.

| Values entry | Default key | Contents |
| --- | --- | --- |
| `database.runtimeSecret` | `database-url` | URL for the login named by `database.runtimeRole` |
| `database.migrationSecret` | `database-url` | URL for the schema owner |
| `attestationSecret` | `attestation-key` | Stable, high-entropy signing key shared by runtime components |
| `api.tokensSecret` / `mcp.tokensSecret` | `api-tokens` / `mcp-tokens` | Static bearer mappings, with agent credentials only for MCP |
| `api.oidcSecret` / `mcp.oidcSecret` | `config.json` | OIDC identity configuration in JSON |

Configure exactly one authentication source for each active facade. A
projected OIDC Secret can update in place. Restart pods after changing static
tokens, attestation credentials or connection URLs. Use the same image digest
for all components and retain verification keys for existing attestations.

The migration job uses the schema-owner Secret. It applies the migrations
bundled in the image and grants the runtime role schema usage, table DML and
sequence access. It restricts audit events and privacy retention receipts to
read and append and the migration ledger to read. Keep application tables
as the only tables in this database's `public` schema. The runtime login
must have no inherited grant or ownership that bypasses these restrictions.

## Install

Create an environment-specific values file that references the provisioned
Secrets.

```yaml
image:
  repository: registry.example.com/memoramum
  digest: sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa
orgScope: org:acme
database:
  migrationSecret: {name: memoramum-schema-db}
  runtimeSecret: {name: memoramum-runtime-db}
  runtimeRole: memoramum_app
  caSecret: {name: managed-postgres-ca}
attestationSecret: {name: memoramum-attestation}
api:
  tokensSecret: {name: memoramum-api-tokens}
mcp:
  oidcSecret: {name: memoramum-mcp-oidc}
  allowedHosts: memoramum-mcp:8386,mcp.example.com
telemetry:
  endpoint: https://otel.example.com
```

Set `mcp.allowedHosts` to the exact Host forms clients or the ingress forward.
Apply the [organization bootstrap sequence](../README.md#bootstrap-the-first-organization)
using the corresponding system credential.

```sh
helm upgrade --install memoramum deploy/helm --namespace memory --create-namespace \
  --values production.yaml --wait --timeout 15m
```

Provision Secrets in `memory` before the command. Helm runs the migration
hook to completion before applying Deployments. Failed hooks block the
rollout. Use `kubectl -n memory logs job/memoramum-migrate` to diagnose the
migration phase. Helm replaces the migration Job and script ConfigMap on the
next install or upgrade. After uninstall, delete any retained
`job/memoramum-migrate` and `configmap/memoramum-sql` when their logs are no
longer needed.

## Upgrade and scale

Before upgrading the image, take a recovery snapshot, quiesce client traffic
and suspend controllers that might change replica counts. Scale each
Deployment to zero and wait for all application pods to terminate. The
migration hook runs before Helm updates existing Deployments, so leaving old
writers running can expose the new schema to incompatible code.

```sh
kubectl -n memory scale deploy/memoramum-api deploy/memoramum-mcp deploy/memoramum-worker --replicas=0
kubectl -n memory wait --for=delete pod \
  -l 'app.kubernetes.io/instance=memoramum,app.kubernetes.io/component in (api,mcp,worker)' \
  --timeout=5m
helm upgrade memoramum deploy/helm --namespace memory --values production.yaml --wait --timeout 15m
```

If all selected pods already terminated, proceed after verifying none remain.
The migration ledger has no automatic down path. For a failed upgrade,
inspect the migration Job and confirm schema compatibility before reinstating
the previous workload version. Restore a verified snapshot if recovery
requires reverting the schema.

Tune `api.replicas`, `mcp.replicas` and `worker.replicas` in the values file.
MCP is stateless and worker job scheduling is coordinated through PostgreSQL
advisory locks. Budget up to ten pooled connections per API, MCP or worker
pod, additional guard connections for workers, and headroom for migration.
Each facade exposes separate startup, liveness and readiness probes. The
worker's readiness probe checks the database schema and privileges.
Monitor successful scheduled runs and their latency independently of pod
readiness.

## Enable ingress, network policy or hosted providers

Set `ingress.enabled`, the class, the API and MCP DNS names, and the name of
an existing TLS Secret whose certificate covers both names. The chart routes
`/v1` on the API host and exactly `/mcp` on the MCP host. Use annotations
appropriate for your controller to preserve the Authorization and Host
headers, redirect HTTP to HTTPS, and allow MCP streaming without proxy
buffering. See the [hosting guide](../README.md#host-the-runtime-image) for
limits and proxy configuration.

Setting `networkPolicy.enabled` isolates release pods in both directions
when supported by the CNI. Supply the ingress controller or other internal
client peers in `networkPolicy.ingressFrom` and add explicit egress rules for
DNS, managed PostgreSQL, telemetry and any configured model providers. Hook
pods carry the same release labels, so the existing policy must permit
migration traffic before an upgrade. To constrain the initial migration,
apply equivalent namespace policy before installation. Use your CNI's
egress controls when provider endpoints require hostname-based filtering.

Use `telemetry.endpoint` for your OTLP collector and `telemetry.protocol` to
match its receiver. All three running components export with distinct service
names. Use `extraEnv` and `extraEnvFrom` on the relevant component to supply
delegations and provider configuration. Use `extraSecretFiles` to project
provider credentials by name and key under `/run/memoramum`. For example:

```yaml
worker:
  extraSecretFiles:
    - {name: model-provider, key: api-key, path: extraction-key}
  extraEnv:
    - {name: MEMORAMUM_EXTRACTOR, value: openai}
    - {name: MEMORAMUM_EXTRACTION_MODEL, value: your-extraction-model}
    - {name: MEMORAMUM_EXTRACTION_BASE_URL, value: "https://models.example.com/v1"}
    - {name: MEMORAMUM_EXTRACTION_API_KEY_FILE, value: /run/memoramum/extraction-key}
```

Apply shared model settings consistently to the components that use them.
Give each projected file a unique relative path. The chart reserves
`database-url`, `attestation-key`, `ca.crt`, `api-tokens` and `oidc.json`.

## Verify the chart

With Helm and Python 3 with PyYAML on the path, run
`deploy/helm/tests/render.sh` from the repository root. The check lints and
renders the chart with and without ingress and NetworkPolicy. It verifies
replica overrides, probes, credential isolation and rejection of mixed
authentication.
