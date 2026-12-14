# ADR-0023 — Commit extraction outputs with episode receipts

**Status:** accepted · **Context docs:** [07](../07-operations.md), [06](../06-audit-privacy-security.md)

## Decision

Track completed extraction by episode ID in `extraction_receipts`. Poll content-bearing
episodes with no receipt, retaining the per-scope debounce and accumulation cap.
A transaction-scoped advisory lock admits one extraction pass per scope. The pass reads
its episodes, invokes the normal write pipeline, and commits memories, pending asks,
audit events and receipts together. A failed pass rolls back all its effects and remains
eligible for retry. Disabled extraction leaves episodes unprocessed; a scope without an
enrolled writer records completion without learning anything.

The pass takes the shared erasure lock before reading episodes. Erasure takes the same
lock exclusively, so an extraction pass cannot reintroduce a source concurrently erased.
Migration backfills receipts for visible episodes covered by existing scope watermarks.
The old watermark remains informational; admission depends only on episode receipts.

## Alternatives considered

- **Continue using a timestamp watermark.** `recorded_at` reflects transaction time,
  not commit order. An earlier transaction can commit after the watermark advances and
  its episode would never be extracted.
- **Commit each candidate separately.** A crash before batch completion would retry
  committed outputs, including pending confirmation prompts.

## Why episode receipts win here

Receipt absence identifies work still owed regardless of commit order. One Postgres
transaction makes retries safe for every write-pipeline verdict, including `ask`, without
adding a separate queue or changing memory lifecycle semantics.

## Costs accepted

One small receipt row is retained per processed episode. Migration preserves the old
watermark's interpretation of previously visible data; it cannot identify episodes an
older deployment already skipped incorrectly. The per-scope transaction includes model
calls and holds its connection and shared erasure lock until the batch finishes. Large
batches and slow models therefore require deployment limits and monitoring.
