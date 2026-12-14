# ADR-0024 — Recheck source access when delivering or comparing memories

**Status:** accepted · **Context docs:** [01](../01-concepts-and-scopes.md), [02](../02-data-model.md), [04](../04-agent-interface.md), [05](../05-policy.md), [06](../06-audit-privacy-security.md)

## Decision

Keep one owning scope. Record only additional source restrictions in
`memory_source_scopes`. A write inherits its episodes' scopes and each parent
memory's scope and requirements. Check current permissions and membership
freshness for all requirements before ranking candidates or revealing a match.
The complete derivation graph remains available for audit, quarantine and erasure.

An authorized promotion releases the approved fact to its destination. The
private evidence stays protected. The other narrow case is a routed IDE
`codebase_convention` based on a personal development observation, as specified
in [ADR-0013](0013-dev-time-routing-defaults.md). Its shareable statement belongs
in the touched module or project. This exception does not release other sources.

Agent status and record inspection are deliveries under [ADR-0006](0006-log-reads.md).
Log their IDs without changing recall recency. Omit query text, focus, justifications
and free-form review notes from new audit envelopes. Retain the structured fields
needed for decision replay. A delegated agent remains subject to access checks
even when the represented user could obtain a broader personal data export.

## Alternatives considered

- Checking only the owning scope misses a revocation on a parent source.
- Walking the full graph at every read conflates erasure lineage with access
  restrictions and would undo deliberate promotions.
- Caching the permitted principals makes revocation depend on cache invalidation.

## Why source requirements win here

Sage can still recall an approved workspace fact for a colleague outside the
original channel. A private derivative in another thread stops surfacing when
Dana leaves the source channel. Neither case requires rewriting the evidence.

## Costs accepted

Additional lookups scale with distinct source scopes, and each deriving write
must maintain the restrictions. The upgrade conservatively restricts ambiguous
legacy links. Older event payloads retain their original contents and hashes.
