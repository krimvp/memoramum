# Memoramum hosting review

Reviewed against `db873e9` on 14 December 2026. The target is a private,
single-organization memory service behind a managed ingress. The two HTTP
facades share policy and lifecycle logic. Postgres remains the transaction
boundary for facts, evidence, decisions and reads.

## Findings and regression coverage

| Risk identified | Change | Evidence |
| --- | --- | --- |
| Missing tokens could enable development identity. A harness could assert users outside its authority. | Production startup validates credentials, signing key and MCP host configuration. Each delegated pair requires an explicit grant. | [Hosted authentication](../tests/test_hosted_auth.py) |
| Platform administration, source registration and approval checks varied by entry point. | Require platform authority, check evidence against the actual flow, serialize approvals and recheck policy before enactment. | [Policy gates](../tests/test_service_policy_gates.py) |
| Access to a destination could outlive access to its source. Inventory or duplicate matches could reveal restricted records. | Check inherited restrictions and current membership before delivery and comparison. Preserve explicit sharing decisions and restrict raw evidence. | [Contract tests](../tests/test_hosted_contract.py) |
| A crash could duplicate pending asks. A late commit could fall behind a timestamp cursor. | Commit a receipt for each processed episode in the same transaction as the resulting writes. Serialize overlapping passes. | [Job faults and concurrency](../tests/test_job_safety.py) |
| Archived records could escape hard expiry. Unresolved asks could retain erased text. | Enforce hard TTL across inactive states, close linked asks, remove payloads and keep tombstones terminal. | [Lifecycle tests](../tests/test_job_safety.py) |
| Free text could persist in audit details. A broken predecessor link could evade verification. | Limit event details by action and verify the link as well as the hash. Retain the structured inputs for policy replay. | [Audit privacy](../tests/test_audit_privacy.py) |
| Duplicate scheduling, migration races and local time zones affected reliability. The test fixture dropped the public schema. | Persist successful runs, coordinate jobs and migrations, set pooled connections to UTC and isolate each test run in a private schema. | [Hosting tests](../tests/test_hosting.py) and [fixture](../tests/conftest.py) |
| Operational diagnostics lacked consistent correlation and data minimization. | Emit structured logs, request IDs, traces and metrics at the process boundary. Exercise actual OTLP payloads. | [Telemetry tests](../tests/test_telemetry.py) |

## Hosted release checks

The follow-up review starting at `6867be6` adds these repeatable checks.

| Boundary | Evidence | Still specific to the installation |
| --- | --- | --- |
| Organization and identity | [Database mismatch](../tests/test_enterprise_contract.py) and [signed access token tests](../tests/test_oidc_identity.py) | Unique org IDs, TLS, issuer mappings, key distribution and revocation latency |
| Models and visibility | [Local HTTP provider tests](../tests/test_model_providers.py), [vector rebuild](../tests/test_reembed.py) and [mixed workload](benchmark/README.md) | Model quality, egress terms, throughput and token cost on representative traffic |
| Recovery | [Standby promotion](ha/failover.py) and [backup replay](recovery/README.md) | Managed database failover, backup protection, independent erasure history and recovery objectives |
| Packaging and signals | [Helm profiles](helm/README.md), image scan and [monitoring check](monitoring/check.py) | Cluster policy, trusted registry, real ingress, durable telemetry and alert delivery |
| Privacy | [Retention tests](../tests/test_privacy_retention.py) and [screening fixtures](privacy.md) | Data classification coverage, retention periods and review of older copies |

## Rollout decision

Start with the [local stack](README.md) and a private staging environment.
Before admitting sensitive workloads, verify the following with the actual
deployment configuration.

- Check delegated identity against the serving harness, rehearse credential
  rotation and require TLS. A bearer grant alone does not establish human presence.
- Reconcile historical extraction gaps and review conservatively restricted
  legacy derivations. Backfills cannot reconstruct evidence an older writer
  omitted. Drain old writers during this upgrade.
- Benchmark typical and wide scope chains, large inventories and nightly
  sweeps against representative data. Test worker interruption and database
  failover. Session locks release on disconnect. Size pools and request limits
  against measured concurrency.
- Confirm what data may leave the service, including optional model inputs.
  Validate the PII detector against a representative corpus. The supplied
  development models are disabled in production.
- Verify retention, recovery after erasure, backup expiry and audit access with
  the operator. Signed SQL-state checks cover the live application records.
  Historical logs, backups and external systems need their own controls.
