# ADR-0027 — Keep restored databases sealed through erasure replay

**Status:** accepted · **Context docs:** [06](../06-audit-privacy-security.md), [07](../07-operations.md)

## Decision

Use an exported PostgreSQL snapshot for the logical dump and its erasure baseline. Authenticate the dump manifest and a separately retained export of completed, verified erasures missing from the snapshot. Rehearse on an empty, sealed PostgreSQL database and replay the missing requests through the service’s erasure pipeline. Record the snapshot and export cutoffs, table counts, elapsed time and replay signatures.

## Alternatives considered

Logical dumps alone preserve the snapshot but can reintroduce erased data. Re-running requests from a verified independent export makes replay possible after source loss, within the coverage of that export. Physical backups and WAL archiving can reduce data loss for a managed deployment and still require an erasure reconciliation gate at the chosen recovery point.

## Why replay before opening access wins here

Existing erasure rules traverse the snapshot’s derivations and scrub its retained copies, which may differ from the rows in the source when it first processed the request. Keeping application access closed prevents reads of restored data until verification completes.

## Costs accepted

Operators must retain encrypted backup and independent erasure evidence, preserve signing key access, and establish complete erasure coverage through cutover. Replay signatures cover logical erasure on the recovery copy. The rehearsal leaves release and provider-specific backup retention to the deployment. See the [recovery runbook](../../deploy/recovery/README.md).
