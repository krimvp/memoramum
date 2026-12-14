"""Bound the age of retained verbatim episodes and confirmation copies."""

from __future__ import annotations

import os
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from uuid import uuid4


@dataclass(frozen=True)
class RetentionPolicy:
    raw_episode_days: int
    pending_action_days: int
    batch_size: int

    def __post_init__(self):
        if not (0 <= self.raw_episode_days <= 36_500 and 0 <= self.pending_action_days <= 36_500):
            raise ValueError("privacy retention days must be between 0 and 36500")
        if not 1 <= self.batch_size <= 10_000:
            raise ValueError("privacy retention batch size must be between 1 and 10000")


def settings_from_env() -> RetentionPolicy:
    return RetentionPolicy(
        raw_episode_days=int(os.environ.get("MEMORAMUM_RAW_EPISODE_RETENTION_DAYS", "0")),
        pending_action_days=int(os.environ.get("MEMORAMUM_PENDING_ACTION_RETENTION_DAYS", "0")),
        batch_size=int(os.environ.get("MEMORAMUM_PRIVACY_RETENTION_BATCH_SIZE", "500")),
    )


_EPISODES = """
    SELECT id, 'excerpt_removed' AS disposition
    FROM episodes WHERE content IS NOT NULL AND recorded_at <= %s
    ORDER BY recorded_at, id LIMIT %s FOR UPDATE
"""
_PENDING = """
    SELECT id, CASE WHEN resolved_at IS NULL THEN 'expired' ELSE 'copy_removed' END AS disposition
    FROM pending_actions WHERE created_at <= %s
      AND (resolved_at IS NULL OR payload <> '{}'::jsonb OR note IS NOT NULL
           OR ask_prompt NOT IN ('[expired]', '[erased]', '[resolved]'))
    ORDER BY created_at, id LIMIT %s FOR UPDATE
"""
_SCRUB_EPISODES = "UPDATE episodes SET content=NULL"
_SCRUB_PENDING = """
    UPDATE pending_actions SET payload='{}'::jsonb, ask_prompt='[expired]', note=NULL,
        approved=coalesce(approved, false),
        resolved_at=coalesce(resolved_at, %s)
"""


def _scrub(cur, *, kind, select, update, days, batch_size, now, run_id):
    cutoff = now - timedelta(days=days)
    params = (cutoff, batch_size)
    if kind == "pending_action":
        params += (now,)
    return cur.execute(
        f"""
        WITH due AS ({select}), scrubbed AS (
            {update} WHERE id IN (SELECT id FROM due) RETURNING id
        )
        INSERT INTO privacy_retention_receipts
            (object_kind, object_id, run_id, actor, policy_days, cutoff, processed_at, disposition)
        SELECT %s, s.id, %s, 'system:retention', %s, %s, %s, due.disposition
        FROM scrubbed s JOIN due ON due.id=s.id
        RETURNING disposition
        """,
        (*params, kind, run_id, days, cutoff, now),
    ).fetchall()


def run(service, now: datetime | None = None) -> dict:
    """Scrub one bounded batch per policy and persist metadata-only receipts."""
    settings = settings_from_env()
    counts = {"episodes_scrubbed": 0, "pending_actions_expired": 0, "resolved_copies_scrubbed": 0}
    if not (settings.raw_episode_days or settings.pending_action_days):
        return counts
    now = datetime.now(timezone.utc) if now is None else now
    if now.utcoffset() is None:
        raise ValueError("privacy retention requires a timezone-aware clock")
    run_id = str(uuid4())
    with service.pool.connection() as conn:
        cur = conn.cursor()
        # Erasure and the source-derived write path share this fence.
        cur.execute("SELECT pg_advisory_xact_lock(hashtext('memoramum/erasure'))")
        if settings.raw_episode_days:
            rows = _scrub(cur, kind="episode", select=_EPISODES, update=_SCRUB_EPISODES,
                          days=settings.raw_episode_days, batch_size=settings.batch_size,
                          now=now, run_id=run_id)
            counts["episodes_scrubbed"] = len(rows)
        if settings.pending_action_days:
            rows = _scrub(cur, kind="pending_action", select=_PENDING, update=_SCRUB_PENDING,
                          days=settings.pending_action_days, batch_size=settings.batch_size,
                          now=now, run_id=run_id)
            counts["pending_actions_expired"] = sum(row["disposition"] == "expired" for row in rows)
            counts["resolved_copies_scrubbed"] = len(rows) - counts["pending_actions_expired"]
    return {**counts, "run_id": run_id}
