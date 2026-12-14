"""Preserve non-released source restrictions separately from provenance (ADR-0024)."""

from __future__ import annotations

from . import scopes


def inherit(cur, memory_id, *, episodes=(), parents=(), share_convention=False) -> None:
    """Capture direct evidence and parents' effective restrictions at derivation.

    Flattened links retained for erasure are deliberately absent here. They
    would reintroduce a restriction that a promotion had already released.
    """
    if not episodes and not parents:
        return
    cur.execute(
        """
        INSERT INTO memory_source_scopes (memory_id, scope_id)
        SELECT m.id, sources.scope_id
        FROM memories m CROSS JOIN (
            SELECT scope_id FROM episodes
            WHERE id=ANY(%s::uuid[]) AND NOT (%s AND source_kind='dev_observation')
            UNION
            SELECT scope_id FROM memories WHERE id=ANY(%s::uuid[])
            UNION
            SELECT scope_id FROM memory_source_scopes WHERE memory_id=ANY(%s::uuid[])
        ) sources
        WHERE m.id=%s AND m.scope_id <> sources.scope_id
        ON CONFLICT DO NOTHING
        """,
        (list(episodes), share_convention, list(parents), list(parents), memory_id),
    )


def candidate_filter(cur, principal, chain, bound_seconds, gates=("true", ())):
    """Apply source visibility before ranking, including on the pinned leg.

    Query only extra source scopes used by the candidate destinations. An
    unknown or concurrently added requirement fails closed until the next read.
    """
    if not chain or principal.kind == "system":
        return gates
    required = cur.execute(
        """SELECT DISTINCT r.scope_id FROM memory_source_scopes r
           JOIN memories m ON m.id=r.memory_id WHERE m.scope_id=ANY(%s)""",
        (chain,),
    ).fetchall()
    allowed = [
        r["scope_id"]
        for r in required
        if scopes.readable(cur, principal, r["scope_id"])
    ]
    if allowed:
        blocked, _ = scopes.stale_membership(cur, allowed, None, bound_seconds)
        allowed = [scope for scope in allowed if scope not in blocked]
    return (
        (
            f"({gates[0]}) AND NOT EXISTS (SELECT 1 FROM memory_source_scopes required"
            " WHERE required.memory_id=m.id AND NOT (required.scope_id=ANY(%s::text[])))"
        ),
        [*gates[1], allowed],
    )
