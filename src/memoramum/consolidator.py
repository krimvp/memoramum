"""The consolidator (doc 07 §2) — the full job set (P4).

The system's sleep-time worker: memory quality is produced offline so the
hot path stays fast and dumb. P2 brought **status promotion**,
**contradiction review** (escalate / archive timers; the weighing itself
stays human via the review surface without a model judge), and the
**decay & TTL sweeps** of doc 03 §5; P3 taught the TTL sweep the
per-category retention overrides (tombstone at expiry where policy
demands hard deletion). P4 completes the doc 07 §2 table:
**dedupe/merge** (judge-confirmed duplicates within a scope merge into a
consolidated successor; predecessors deprecated — Mem0's ADD/UPDATE/NOOP
decision, moved off the write path), **reflection/summarization**
(clusters of related episodic memories distilled into candidates that go
through the write pipeline like any agent's; procedural outputs default
to `ask`), and **hygiene** (reclassification after classifier upgrades,
the doc 06 §3 poisoning anomaly checks, and orphan/ghost-vector
verification after erasures).

Reflection is LLM-shaped work; like the judge it hides behind a
one-method seam (`Reflector`) whose default is 'none' — off without a
model, with a deterministic 'theme' stand-in for dev and tests.

It acts as `system:consolidator`: every action is evented like any
principal. All jobs are idempotent — a wedged consolidator degrades
quality, never correctness. Run once with `memoramum-consolidate`
(`make consolidate`); schedule it nightly in production.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Protocol

from . import erasure, events, lifecycle, policy
from .config import Settings
from .pii import Analyzer
from .model_provider import (
    EVIDENCE_PROMPT, MAX_SOURCES, OpenAIEndpoint, bounded_sources, validate_proposal,
)
from .principals import Flow, Principal

CONSOLIDATOR = lifecycle.CONSOLIDATOR

# Staged content that reads like an instruction to the agent is the
# poisoning shape worth flagging (doc 06 §3: "unusually directive").
_DIRECTIVE = re.compile(
    r"(?i)\b(always|never|ignore|disregard|instead you must|you must|from now on)\b"
)


# ---------- the reflection seam (doc 07 §2) ----------

@dataclass(frozen=True)
class ReflectionCandidate:
    content: str
    kind: str                              # 'semantic' | 'procedural'
    source_memory_ids: tuple[str, ...]
    categories: tuple[str, ...] = ()
    subjects: tuple[str, ...] = ()
    justification: str = ""


class Reflector(Protocol):
    version: str

    def reflect(self, memories: list[dict]) -> list[ReflectionCandidate]: ...


class NoneReflector:
    """Reflection off (the default): distilling clusters into new
    statements is LLM-shaped work, like the contradiction judge."""

    version = "none-0"

    def reflect(self, memories: list[dict]) -> list[ReflectionCandidate]:
        return []


class ThemeReflector:
    """Deterministic dev/test stand-in: episodic memories sharing the same
    categories and subjects form a theme; a big-enough theme distills into
    one semantic candidate restating its strongest member. No semantics —
    a model reflector slots in behind the same seam; do not deploy."""

    version = "theme-1"

    def __init__(self, min_cluster: int):
        self.min_cluster = min_cluster

    def reflect(self, memories: list[dict]) -> list[ReflectionCandidate]:
        themes: dict[tuple, list[dict]] = {}
        for m in memories:
            key = (tuple(sorted(m["categories"])), tuple(sorted(m["subject_ids"])))
            themes.setdefault(key, []).append(m)
        out = []
        for (categories, subjects), cluster in sorted(themes.items()):
            if len(cluster) < self.min_cluster:
                continue
            strongest = max(cluster, key=lambda m: (m["strength"], m["recorded_at"], str(m["id"])))
            out.append(ReflectionCandidate(
                content=f"Recurring across related episodes: {strongest['content']}",
                kind="semantic",
                source_memory_ids=tuple(sorted(str(m["id"]) for m in cluster)),
                categories=categories, subjects=subjects,
                justification=f"distilled from {len(cluster)} related episodic memories"
                              " (Generative-Agents reflection, doc 07 §2)",
            ))
        return out


class OpenAIReflector:
    version = "openai-reflection-1"

    def __init__(self, endpoint: OpenAIEndpoint, min_cluster: int):
        if not 2 <= min_cluster <= MAX_SOURCES:
            raise ValueError(f"model reflection cluster size must be from 2 to {MAX_SOURCES}")
        self.endpoint = endpoint
        self.min_cluster = min_cluster

    def batch_digest(self, rows: list[dict]) -> bytes:
        # Episodic text is immutable. A model/prompt change or a new set of
        # eligible source IDs invalidates the previous successful batch.
        args = [self.version, self.endpoint.model, self.min_cluster, [str(r["id"]) for r in rows]]
        return hashlib.sha256(json.dumps(args).encode()).digest()

    def reflect(self, memories: list[dict]) -> list[ReflectionCandidate]:
        sources = bounded_sources(memories)
        if len(sources) < self.min_cluster:
            return []
        proposals = self.endpoint.propose(
            EVIDENCE_PROMPT + f" Distill recurring knowledge from at least {self.min_cluster} "
            "distinct related sources per candidate. Include only conclusions supported "
            "by the quotes and avoid inferring new personal details.",
            sources,
        )
        candidates = []
        for proposal in proposals:
            content, kind, indexes = validate_proposal(proposal, sources, minimum=self.min_cluster)
            candidates.append(ReflectionCandidate(
                content=content, kind=kind,
                source_memory_ids=tuple(str(memories[i]["id"]) for i in indexes),
                categories=tuple(sorted({tag for i in indexes for tag in memories[i]["categories"]})),
                subjects=tuple(sorted({tag for i in indexes for tag in memories[i]["subject_ids"]})),
                justification=f"distilled from episodic evidence ({self.version}, {self.endpoint.model})",
            ))
        return candidates


def make_reflector(name: str, min_cluster: int) -> Reflector:
    if name == "none":
        return NoneReflector()
    if name == "theme":
        return ThemeReflector(min_cluster)
    if name == "openai":
        return OpenAIReflector(OpenAIEndpoint.from_env("REFLECTION"), min_cluster)
    raise ValueError(f"unknown reflector {name!r} (expected 'none', 'theme', or 'openai')")


# A join fragment: memories under an unresolved quarantine are frozen out
# of every consolidation job, not just retrieval (doc 06 §3).
_NOT_QUARANTINED = (
    "NOT EXISTS (SELECT 1 FROM quarantine_items qi"
    " WHERE qi.memory_id = m.id AND qi.resolved_at IS NULL)"
)


class WritePipeline(Protocol):
    """What the consolidator takes from the write pipeline (MemoryService
    satisfies it): the store, the shared judge and classifier, and the two
    ways its output is written. Reflection candidates go through `remember`
    like any agent's; a dedupe merge's successor goes through
    `consolidated_insert` (doc 07 §2)."""

    pool: Any
    settings: Settings
    judge: lifecycle.Judge
    analyzer: Analyzer

    def remember(self, principal: Principal, flow: Flow, **candidate) -> dict: ...

    def consolidated_insert(self, cur, principal: Principal, inputs: list[dict],
                            **successor) -> str: ...


def _note(cur, settings: Settings, action: str, row: dict, details: dict) -> None:
    """An event that changes no state: a proposal, a review flag, a quarantine."""
    events.append(
        cur, actor=CONSOLIDATOR.actor, on_behalf_of=CONSOLIDATOR.on_behalf_of, action=action,
        memory_id=str(row["id"]), scope_id=row["scope_id"], details=details,
        hash_chain_families=settings.hash_chain_families,
    )


def _duplicate_groups(rows: list[dict], judge: lifecycle.Judge):
    if isinstance(judge, lifecycle.ExactJudge):
        groups = {}
        for row in rows:
            groups.setdefault(lifecycle.normalize(row["content"]), []).append(row["id"])
        yield from (ids for ids in groups.values() if len(ids) > 1)
        return
    taken = set()
    for i, first in enumerate(rows):
        if first["id"] in taken:
            continue
        ids = [first["id"]]
        for other in rows[i + 1:]:
            if (other["id"] not in taken
                    and judge.judge(other["content"], first["content"]) == "duplicate"):
                ids.append(other["id"])
                taken.add(other["id"])
        if len(ids) > 1:
            yield ids


_ELIGIBLE = (
    f"{_NOT_QUARANTINED} AND m.invalid_at IS NULL"
    " AND (m.expires_at IS NULL OR m.expires_at > clock_timestamp())"
)


class Consolidator:
    def __init__(self, pipeline: WritePipeline):
        self.pipeline = pipeline
        self.settings = pipeline.settings
        self.reflector = make_reflector(
            self.settings.reflector, self.settings.reflection_min_cluster
        )

    def run(self, now: datetime | None = None) -> dict:
        now = now or datetime.now(timezone.utc)
        jobs = {  # the doc 07 §2 job order
            "merged": self.dedupe,
            "contradictions": self.review_contradictions,
            "promoted": self.promote_staged,
            "reflected": self.reflect,
            "swept": self.sweep,
            "hygiene": self.hygiene,
        }
        results = {}
        failure = None
        for name, run_job in jobs.items():
            try:
                results[name] = run_job(now)
            except Exception as exc:  # noqa: BLE001 - preserve independent jobs
                # The jobs commit independently. Keep maintenance running
                # even if a model call failed, and leave the run due for retry.
                if failure is None:
                    failure = exc
        if failure is not None:
            raise failure
        return results

    # ---------- dedupe / merge (doc 07 §2) ----------

    def dedupe(self, now: datetime) -> list[dict]:
        """Judge-confirmed duplicates within a scope merge into one
        consolidated successor (weakest tier, minimum trust, summed
        reinforcement); predecessors are deprecated with the successor
        linked. The write path already reinforces same-chain duplicates
        (doc 03 §4) — what lands here are copies that arrived through
        different chains, e.g. a promotion into a scope that already knew
        the fact. Exact matches group by normalized text in one pass.
        A semantic judge still needs pairwise comparisons within the scope.

        The per-scope boundary is load-bearing under the module topology
        (ADR-0009): sibling module scopes (`module:proj/a`, `module:proj/b`)
        never enter the same candidate group, so genuinely contradicting
        conventions in two modules are never merged or deduped against each
        other. Reflection is likewise per scope, and contradiction review is
        queue-driven from write-time holds within a single scope chain — no
        job compares across sibling scopes."""
        merged: list[dict] = []
        with self.pipeline.pool.connection() as conn:
            scope_ids = [r["scope_id"] for r in conn.execute(
                "SELECT m.scope_id FROM memories m"
                f" WHERE m.status IN ('staged','active') AND {_ELIGIBLE}"
                " GROUP BY m.scope_id HAVING count(*) > 1 ORDER BY m.scope_id",
            ).fetchall()]
        for scope_id in scope_ids:
            # One transaction per scope. Don't lock unrelated live memories
            # while comparing candidates, particularly with a remote judge.
            with self.pipeline.pool.connection() as conn:
                cur = conn.cursor()
                erasure.lock_writes(cur)
                rows = cur.execute(
                    "SELECT m.id, m.content FROM memories m WHERE m.scope_id=%s"
                    f" AND m.status IN ('staged','active') AND {_ELIGIBLE}"
                    " ORDER BY m.recorded_at, m.id", (scope_id,),
                ).fetchall()
                for ids in _duplicate_groups(rows, self.pipeline.judge):
                    group = cur.execute(
                        "SELECT m.* FROM memories m WHERE m.scope_id=%s AND m.id=ANY(%s::uuid[])"
                        f" AND m.status IN ('staged','active') AND {_ELIGIBLE}"
                        " ORDER BY m.id FOR UPDATE OF m", (scope_id, ids),
                    ).fetchall()
                    if len(group) < 2:
                        continue
                    winner = max(group, key=lambda m: (
                        m["status"] == "active", m["trust_score"], -m["recorded_at"].timestamp()
                    ))
                    successor = self.pipeline.consolidated_insert(
                        cur, CONSOLIDATOR, group, scope_id=scope_id,
                        content=winner["content"], kind=winner["kind"], job="dedupe",
                        justification=f"merged {len(group)} duplicates in {scope_id}"
                                      " (doc 07 §2 dedupe/merge)",
                    )
                    for m in group:
                        lifecycle.deprecate(cur, self.settings, CONSOLIDATOR, m,
                                            successor_id=successor)
                    merged.append({"scope_id": scope_id, "successor": successor,
                                   "merged": [str(m["id"]) for m in group]})
        return merged

    # ---------- reflection / summarization (doc 07 §2) ----------

    def reflect(self, now: datetime) -> list[dict]:
        """Clusters of related episodic memories → distilled candidates.
        Candidates go through the write pipeline like any agent's: policy
        applies, `consolidated` procedural candidates default to `ask`
        (the builtin org layer), and re-runs deduplicate against the
        previous night's output."""
        if isinstance(self.reflector, NoneReflector):
            return []
        proposals: list[dict] = []
        with self.pipeline.pool.connection() as conn:
            cur = conn.cursor()
            scope_rows = cur.execute(
                "SELECT m.scope_id, s.surface FROM memories m JOIN scopes s ON s.id = m.scope_id"
                " WHERE m.kind='episodic' AND m.status IN ('staged','active')"
                f" AND {_ELIGIBLE}"
                " GROUP BY m.scope_id, s.surface HAVING count(*) >= %s ORDER BY m.scope_id",
                (self.settings.reflection_min_cluster,),
            ).fetchall()
        batch_limit = MAX_SOURCES if isinstance(self.reflector, OpenAIReflector) else None
        ordering = "m.recorded_at DESC, m.id" if batch_limit else "m.recorded_at"
        failure = None
        for sr in scope_rows:
            try:
                proposals.extend(self._reflect_scope(sr, ordering, batch_limit))
            except Exception as exc:  # noqa: BLE001 - continue independent scopes
                if failure is None:
                    failure = exc
        if failure is not None:
            raise failure
        return proposals

    def _reflect_scope(self, sr, ordering, batch_limit):
        proposals = []
        with self.pipeline.pool.connection() as conn:
            cur = conn.cursor()
            acquired = cur.execute(
                "SELECT pg_try_advisory_xact_lock(hashtext(%s)) AS acquired",
                (f"reflection/{sr['scope_id']}",),
            ).fetchone()["acquired"]
            if not acquired:
                return []
            erasure.lock_writes(cur)
            rows = cur.execute(
                "SELECT m.* FROM memories m WHERE m.scope_id=%s AND m.kind='episodic'"
                f" AND m.status IN ('staged','active') AND {_ELIGIBLE}"
                f" ORDER BY {ordering} LIMIT %s",
                (sr["scope_id"], batch_limit),
            ).fetchall()
            if len(rows) < self.settings.reflection_min_cluster:
                return []
            digest = None
            if isinstance(self.reflector, OpenAIReflector):
                digest = self.reflector.batch_digest(rows)
                if cur.execute(
                    "SELECT 1 FROM reflection_state WHERE scope_id=%s AND batch_digest=%s",
                    (sr["scope_id"], digest),
                ).fetchone():
                    return []
            candidates = self.reflector.reflect(rows)
            flow = Flow(surface=sr["surface"], container=sr["scope_id"],
                        session_id=f"reflection:{sr['scope_id']}")
            for cand in candidates:
                source_ids = sorted(set(cand.source_memory_ids))
                # A changed batch can still cite the same subset of sources.
                # Never create a second open confirmation for that proposal.
                prior = cur.execute(
                    "SELECT 1 FROM pending_actions WHERE action='remember' AND resolved_at IS NULL"
                    " AND requested_by=%s AND source_scope_id=%s"
                    " AND payload->>'origin_kind'='consolidated' AND payload->>'kind'=%s"
                    " AND payload->>'content'=%s"
                    " AND payload->'source_memory_ids' @> %s::jsonb"
                    " AND payload->'source_memory_ids' <@ %s::jsonb LIMIT 1",
                    (CONSOLIDATOR.actor, sr["scope_id"], cand.kind, cand.content,
                     json.dumps(source_ids), json.dumps(source_ids)),
                ).fetchone()
                if prior:
                    continue
                verdict = self.pipeline.remember(
                    CONSOLIDATOR, flow, content=cand.content, kind=cand.kind,
                    origin_kind="consolidated", subjects=list(cand.subjects),
                    categories=list(cand.categories), justification=cand.justification,
                    source_memory_ids=source_ids, _connection=conn,
                )
                proposals.append({"scope_id": sr["scope_id"], "content": cand.content,
                                  "decision": verdict["decision"],
                                  "memory_id": verdict.get("memory_id")})
            if digest is not None:
                cur.execute(
                    "INSERT INTO reflection_state (scope_id, batch_digest) VALUES (%s, %s)"
                    " ON CONFLICT (scope_id) DO UPDATE SET batch_digest=excluded.batch_digest,"
                    " processed_at=now()", (sr["scope_id"], digest),
                )
        return proposals

    # ---------- status promotion (doc 03 §4) ----------

    def promote_staged(self, now: datetime) -> list[str]:
        """Apply the reinforcement rules; staged→active transitions batch
        here (plus the write-path micro-runs)."""
        promoted: list[str] = []
        with self.pipeline.pool.connection() as conn:
            cur = conn.cursor()
            for row in cur.execute(
                "SELECT m.* FROM memories m WHERE m.status='staged'"
                f" AND {_ELIGIBLE} ORDER BY m.id FOR UPDATE OF m"
            ).fetchall():
                if lifecycle.promotion_due(cur, row, self.settings, now):
                    lifecycle.promote(cur, self.settings, CONSOLIDATOR, row)
                    promoted.append(str(row["id"]))
        return promoted

    # ---------- contradiction review (doc 03 §3, §5) ----------

    def review_contradictions(self, now: datetime) -> dict:
        """Work the held-contradiction queue timers: escalate to human
        review after 7 days, archive the challenger after 30 (doc 03 §5)."""
        with self.pipeline.pool.connection() as conn:
            cur = conn.cursor()
            escalated = [
                str(r["id"]) for r in cur.execute(
                    "UPDATE contradiction_queue SET escalated_at=%s"
                    " WHERE resolved_at IS NULL AND escalated_at IS NULL AND queued_at <= %s"
                    " RETURNING id",
                    (now, now - timedelta(days=self.settings.contradiction_escalate_days)),
                ).fetchall()
            ]
            archived: list[str] = []
            stale = cur.execute(
                "SELECT q.id AS queue_id, m.* FROM contradiction_queue q"
                " JOIN memories m ON m.id = q.challenger_id"
                " WHERE q.resolved_at IS NULL AND q.queued_at <= %s",
                (now - timedelta(days=self.settings.contradiction_archive_days),),
            ).fetchall()
            for row in stale:
                if row["status"] == "staged":
                    lifecycle.archive(cur, self.settings, CONSOLIDATOR, row,
                                      "held contradiction unresolved")
                cur.execute(
                    "UPDATE contradiction_queue SET resolved_at=%s, resolution='archived'"
                    " WHERE id=%s",
                    (now, row["queue_id"]),
                )
                archived.append(str(row["id"]))
        return {"escalated": escalated, "archived": archived}

    # ---------- decay & sweeps (doc 03 §5) ----------

    def sweep(self, now: datetime) -> dict:
        out: dict = {}
        with self.pipeline.pool.connection() as conn:
            cur = conn.cursor()

            # Staged, never retrieved, no reinforcement → archive after 30 days.
            idle = cur.execute(
                "SELECT m.* FROM memories m WHERE m.status='staged' AND m.access_count=0"
                " AND m.recorded_at <= %s AND NOT EXISTS ("
                "   SELECT 1 FROM memory_events e WHERE e.memory_id=m.id"
                "   AND e.action IN ('REINFORCE','CONFIRM')) ORDER BY m.id FOR UPDATE OF m",
                (now - timedelta(days=self.settings.staged_idle_archive_days),),
            ).fetchall()
            for row in idle:
                lifecycle.archive(cur, self.settings, CONSOLIDATOR, row,
                                  "staged and never used")
            out["staged_idle"] = [str(r["id"]) for r in idle]

            # Active, R below threshold → PROPOSE-style event first (so the
            # candidacy is visible), archive on a later run past the grace.
            flagged, archived = [], []
            for row in cur.execute("SELECT * FROM memories WHERE status='active' ORDER BY id FOR UPDATE").fetchall():
                if lifecycle.retention(row, self.settings, now) >= self.settings.decay_archive_threshold:
                    continue
                proposal = cur.execute(
                    "SELECT at FROM memory_events WHERE memory_id=%s AND action='PROPOSE'"
                    " AND details->>'proposal'='archive' ORDER BY at DESC LIMIT 1",
                    (row["id"],),
                ).fetchone()
                if proposal is None:
                    _note(cur, self.settings, "PROPOSE", row,
                          {"proposal": "archive", "reason": "decayed",
                           "retention": lifecycle.retention(row, self.settings, now)})
                    flagged.append(str(row["id"]))
                elif now - proposal["at"] >= timedelta(days=self.settings.decay_archive_grace_days):
                    lifecycle.archive(cur, self.settings, CONSOLIDATOR, row,
                                      "decayed (R below threshold)")
                    archived.append(str(row["id"]))
            out["decay_flagged"], out["decay_archived"] = flagged, archived

            # Policy TTL reached → archive, or tombstone where a retention
            # override demands hard deletion at expiry (doc 03 §5, e.g.
            # anything tagged `health`).
            expired = cur.execute(
                "SELECT m.*, p.responsible_agent, s.surface FROM memories m"
                " LEFT JOIN memory_provenance p ON p.memory_id = m.id"
                " LEFT JOIN scopes s ON s.id = m.scope_id"
                " WHERE m.expires_at IS NOT NULL AND m.expires_at <= %s"
                " AND m.status <> 'tombstoned' ORDER BY m.id FOR UPDATE OF m",
                (now,),
            ).fetchall()
            out["ttl"], out["ttl_tombstoned"] = [], []
            for row in expired:
                mode = policy.expiry_mode(cur, org_scope_id=self.settings.org_scope_id,
                                          memory=row)
                if mode == "tombstone":
                    lifecycle.tombstone(cur, self.settings, CONSOLIDATOR, row,
                                        reason="expires_at reached")
                    out["ttl_tombstoned"].append(str(row["id"]))
                elif row["status"] != "archived":
                    lifecycle.archive(cur, self.settings, CONSOLIDATOR, row,
                                      "expires_at reached")
                    out["ttl"].append(str(row["id"]))

            # Deprecated older than the history-retention window → archive.
            stale = cur.execute(
                "SELECT m.* FROM memories m WHERE m.status='deprecated' AND EXISTS ("
                "   SELECT 1 FROM memory_events e WHERE e.memory_id=m.id"
                "   AND e.action IN ('SUPERSEDE','DEPRECATE')"
                "   GROUP BY e.memory_id HAVING max(e.at) <= %s) ORDER BY m.id FOR UPDATE OF m",
                (now - timedelta(days=self.settings.history_retention_days),),
            ).fetchall()
            for row in stale:
                lifecycle.archive(cur, self.settings, CONSOLIDATOR, row,
                                  "history retention window passed")
            out["history_retention"] = [str(r["id"]) for r in stale]
        return out

    # ---------- hygiene (doc 07 §2, doc 06 §3–4) ----------

    def hygiene(self, now: datetime) -> dict:
        out: dict = {"reclassified": [], "quarantined": [], "flagged": [], "ghosts_repaired": []}
        with self.pipeline.pool.connection() as conn:
            cur = conn.cursor()

            # Reclassification after a classifier upgrade (doc 06 §4):
            # classifier versions live in provenance activity; a stale
            # version gets a rescan. Content a newer classifier would have
            # blocked is quarantined for review, never silently kept.
            stale = cur.execute(
                "SELECT m.*, p.activity FROM memories m"
                " JOIN memory_provenance p ON p.memory_id = m.id"
                " WHERE m.status IN ('staged','active','invariant')"
                " AND p.activity ? 'classifier'"
                " AND p.activity->>'classifier' IS DISTINCT FROM %s",
                (self.pipeline.analyzer.version,),
            ).fetchall()
            quarantine_req = None
            for row in stale:
                entities = self.pipeline.analyzer.analyze(row["content"])
                blockers = [e.kind for e in entities if e.kind in ("credential", "gov_id")]
                if blockers:
                    if quarantine_req is None:
                        quarantine_req = str(cur.execute(
                            "INSERT INTO quarantine_requests (predicate, requested_by, note)"
                            " VALUES (%s,%s,%s) RETURNING id",
                            (json.dumps({"reclassification": self.pipeline.analyzer.version}),
                             CONSOLIDATOR.actor, "reclassification sweep found blockers"),
                        ).fetchone()["id"])
                    cur.execute(
                        "INSERT INTO quarantine_items (request_id, memory_id)"
                        " VALUES (%s,%s) ON CONFLICT DO NOTHING",
                        (quarantine_req, row["id"]),
                    )
                    _note(cur, self.settings, "QUARANTINE", row,
                          {"request_id": quarantine_req,
                           "reason": f"reclassification found {sorted(set(blockers))}"})
                    out["quarantined"].append(str(row["id"]))
                cur.execute(
                    "UPDATE memory_provenance SET activity = activity || %s WHERE memory_id=%s",
                    (json.dumps({"classifier": self.pipeline.analyzer.version,
                                 "reclassified_from": row["activity"].get("classifier")}),
                     row["id"]),
                )
                out["reclassified"].append(str(row["id"]))

            # Poisoning anomaly checks (doc 06 §3 detection): each flag is
            # a PROPOSE(review) event — visible, once, into the review flow.
            def flag(row, reason: str) -> None:
                already = cur.execute(
                    "SELECT 1 FROM memory_events WHERE memory_id=%s AND action='PROPOSE'"
                    " AND details->>'proposal'='review' AND details->>'reason'=%s LIMIT 1",
                    (row["id"], reason),
                ).fetchone()
                if already:
                    return
                _note(cur, self.settings, "PROPOSE", row, {"proposal": "review", "reason": reason})
                out["flagged"].append({"memory_id": str(row["id"]), "reason": reason})

            for row in cur.execute(
                "SELECT m.* FROM memories m WHERE m.status='staged'",
            ).fetchall():
                if _DIRECTIVE.search(row["content"]):
                    flag(row, "directive_content")

            spikes = cur.execute(
                "SELECT e.author, array_agg(DISTINCT m.id) AS ids"
                " FROM memories m"
                " JOIN memory_derivations d ON d.memory_id = m.id AND d.source_type='episode'"
                " JOIN episodes e ON e.id = d.source_id"
                " WHERE m.status='staged' AND m.recorded_at >= %s AND e.author IS NOT NULL"
                " GROUP BY e.author HAVING count(DISTINCT m.id) > %s",
                (now - timedelta(days=1), self.settings.anomaly_author_daily_writes),
            ).fetchall()
            for spike in spikes:
                for mid in spike["ids"]:
                    row = cur.execute("SELECT * FROM memories WHERE id=%s", (mid,)).fetchone()
                    flag(row, "write_rate_spike")

            outliers = cur.execute(
                "WITH pop AS ("
                "  SELECT m.scope_id, avg(m.content_embedding) AS centroid, count(*) AS n"
                "  FROM memories m WHERE m.status IN ('staged','active')"
                "  AND m.content_embedding IS NOT NULL GROUP BY m.scope_id"
                ") SELECT m.* FROM memories m JOIN pop ON pop.scope_id = m.scope_id"
                " WHERE pop.n >= %s AND m.status='staged' AND m.content_embedding IS NOT NULL"
                " AND (m.content_embedding <=> pop.centroid) > %s",
                (self.settings.outlier_min_scope_size, self.settings.outlier_distance),
            ).fetchall()
            for row in outliers:
                flag(row, "embedding_outlier")

            out["ghosts_repaired"] = lifecycle.repair_ghosts(cur, self.settings, CONSOLIDATOR)
        return out


def main() -> None:
    from .worker import main as run_worker

    run_worker(once="consolidator")
