# ADR-0028 — Bound private working copies

**Status:** accepted · **Context docs:** [06](../06-audit-privacy-security.md), [07](../07-operations.md)

## Decision

Use independent, opt-in age limits for episode excerpts and pending-action copies. Run a bounded sweep in the worker. Use episode recording time and request creation time as the respective clocks. Keep source IDs and references for provenance and access checks. Close overdue unanswered requests and clear request text while retaining resolution metadata for completed requests.

The sweep shares the erasure fence with extraction and source-dependent writes. Each batch commits metadata-only retention receipts in the same transaction as the scrub. The standard runtime role has insert and read access to these receipts. The existing memory event log and erasure attestations retain their own lifecycle.

## Alternatives considered

Deleting the entire episode row loses the reference used to evaluate source visibility and to enumerate derivations for erasure. Expiring excerpts only after extraction lets an unprocessed queue extend the retention window indefinitely. Applying expiry to existing deployments by default could destroy working copies before operators have established their retention policy.

## Why age-based minimization wins here

The bounded sweep preserves evidence and enforces the same expiry rules on idle systems and backlogged queues. An overdue queue request cannot be approved after expiry, and an excerpt can expire even if extraction never runs.

## Costs accepted

Unprocessed excerpts may expire. Confirmation windows and extraction cadence have to fit the operator's policy. Receipts and other operational metadata have a separate retention concern, as do backups and external source systems.
