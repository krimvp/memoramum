"""Extraction workers (doc 07 §1): `agent_observed` learning.

Debounced background reflection over recent episodes per scope — the
LangMem ReflectionExecutor pattern: accumulate, run at conversation-lull
(default debounce 30 min), never wait past the cap (4 h). The batch
worker here is the polling equivalent of cancel-and-reschedule: a scope
is due when its newest unprocessed episode is older than the debounce,
or its oldest has waited out the cap.

Extraction proposes candidates **through the same write pipeline as any
agent** — policy applies identically (staged by default, PII pipeline,
enrollment gate, POLICY_DECISION events). The worker acts as the agent
enrolled to write in the scope (the scenario's Sage observing #deploys),
with `origin_kind=agent_observed`; a scope no agent may write to learns
nothing, exactly as default-deny demands.

Turning episodes into candidate memories is LLM-shaped work; like the
embedder, judge and PII analyzer it hides behind a one-method seam with
a deterministic local implementation. Run once with `memoramum-extract`
(`make extract`); schedule it in production.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Protocol

from . import erasure, pii, retention, scopes
from .model_provider import (
    EVIDENCE_PROMPT, MAX_SOURCES, OpenAIEndpoint, bounded_sources, validate_proposal,
)
from .principals import Flow, Principal

_OWED_EPISODE = (
    "e.content IS NOT NULL"
    " AND NOT EXISTS (SELECT 1 FROM extraction_receipts r WHERE r.episode_id=e.id)"
    " AND (%s = 0 OR e.recorded_at > clock_timestamp() - make_interval(days => %s))"
)


@dataclass(frozen=True)
class ExtractionCandidate:
    content: str
    kind: str = "semantic"
    categories: tuple[str, ...] = ()
    subjects: tuple[str, ...] = ()
    justification: str = ""
    source_episode_ids: tuple[str, ...] = ()


class Extractor(Protocol):
    version: str

    def extract(self, episodes: list[dict]) -> list[ExtractionCandidate]: ...


class NoneExtractor:
    """Extraction off; episodes accumulate for a model extractor."""

    version = "none-0"

    def extract(self, episodes: list[dict]) -> list[ExtractionCandidate]:
        return []


class MarkerExtractor:
    """Deterministic dev/test stand-in for a model extractor: statements
    their author flagged as standing knowledge ("reminder:", "note:",
    "PSA:", …) become semantic candidates. No inference — a real model
    extractor slots in behind the same seam; do not deploy."""

    version = "marker-1"

    _MARKER = re.compile(
        r"(?im)^\s*(?P<marker>reminder|note|remember|heads[- ]?up|psa|fyi|convention|tactic)[:,]"
        r"\s*(?P<fact>.+?)\s*$"
    )
    # Dev-time markers carry their policy category directly (ADR-0013):
    # 'convention:' → a shared codebase convention, 'tactic:' → a personal
    # task tactic. The others infer category from content below.
    _MARKER_CATEGORY = {"convention": "codebase_convention", "tactic": "task_tactic"}
    _CATEGORY_HINTS: tuple[tuple[str, re.Pattern], ...] = (
        ("process", re.compile(r"(?i)\b(deploy|release|pipeline|schedule|process|review)s?\b")),
        ("preference", re.compile(r"(?i)\bprefers?\b")),
    )

    def extract(self, episodes: list[dict]) -> list[ExtractionCandidate]:
        out: list[ExtractionCandidate] = []
        for ep in episodes:
            for m in self._MARKER.finditer(ep["content"] or ""):
                fact = m.group("fact")
                categories = tuple(
                    c for c, pattern in self._CATEGORY_HINTS if pattern.search(fact)
                )
                marker_category = self._MARKER_CATEGORY.get(m.group("marker").lower())
                if marker_category:
                    categories = (marker_category, *categories)
                out.append(
                    ExtractionCandidate(
                        content=fact,
                        categories=categories,
                        justification=(
                            f"standing statement flagged by {ep['author'] or 'an unknown author'};"
                            " proposed by background extraction (doc 07 §1)"
                        ),
                        source_episode_ids=(str(ep["id"]),),
                    )
                )
        return out


class OpenAIExtractor:
    version = "openai-extraction-1"

    def __init__(self, endpoint: OpenAIEndpoint):
        self.endpoint = endpoint

    def extract(self, episodes: list[dict]) -> list[ExtractionCandidate]:
        sources = bounded_sources(episodes)
        if not sources:
            return []
        proposals = self.endpoint.propose(
            EVIDENCE_PROMPT + " Select durable facts or practices. Each item's content must "
            "exactly equal its single evidence quote. Omit transient events.",
            sources,
        )
        candidates = []
        for proposal in proposals:
            content, kind, indexes = validate_proposal(proposal, sources, minimum=1, verbatim=True)
            candidates.append(ExtractionCandidate(
                content=content, kind=kind,
                justification=f"selected from episode evidence ({self.version}, {self.endpoint.model})",
                source_episode_ids=tuple(str(episodes[i]["id"]) for i in indexes),
            ))
        return candidates


def make_extractor(name: str) -> Extractor:
    if name == "none":
        return NoneExtractor()
    if name == "marker":
        return MarkerExtractor()
    if name == "openai":
        return OpenAIExtractor(OpenAIEndpoint.from_env("EXTRACTION"))
    raise ValueError(f"unknown extractor {name!r} (expected 'none', 'marker', or 'openai')")


class ExtractionWorker:
    def __init__(self, service):
        self.svc = service
        self.settings = service.settings
        self.extractor = make_extractor(self.settings.extractor)

    def run(self, now: datetime | None = None, *, only_scopes: list[str] | None = None) -> dict:
        """Process every due scope (a worker deployment may shard with
        `only_scopes`)."""
        if isinstance(self.extractor, NoneExtractor):
            return {}  # disabled extraction leaves episodes owed to a future extractor
        now = now or datetime.now(timezone.utc)
        out: dict = {}
        failure = None
        for scope in self.due_scopes(now):
            if only_scopes is not None and scope["scope_id"] not in only_scopes:
                continue
            try:
                out[scope["scope_id"]] = self._run_scope(scope["scope_id"])
            except Exception as exc:  # noqa: BLE001 - preserve independent scopes
                # A failed scope keeps its owed episodes. Continue the other
                # transactions before reporting the job failure to the scheduler.
                if failure is None:
                    failure = exc
        if failure is not None:
            raise failure
        return out

    def due_scopes(self, now: datetime) -> list[dict]:
        """Scopes with unprocessed episode content, at conversation-lull
        (newest older than the debounce) or past the accumulation cap."""
        debounce = timedelta(minutes=self.settings.extraction_debounce_minutes)
        cap = timedelta(hours=self.settings.extraction_cap_hours)
        days = retention.settings_from_env().raw_episode_days
        with self.svc.pool.connection() as conn:
            rows = conn.cursor().execute(
                "SELECT e.scope_id, min(e.occurred_at) AS oldest, max(e.occurred_at) AS newest"
                " FROM episodes e"
                f" WHERE {_OWED_EPISODE}"
                " GROUP BY e.scope_id ORDER BY e.scope_id",
                (days, days),
            ).fetchall()
        return [r for r in rows if r["newest"] <= now - debounce or r["oldest"] <= now - cap]

    def _run_scope(self, scope_id: str) -> dict:
        # Try rather than wait: overlapping schedulers skip busy scopes.
        # The transaction lock is released on every exit, including faults.
        with self.svc.pool.connection() as conn:
            acquired = conn.execute(
                "SELECT pg_try_advisory_xact_lock(hashtext(%s)) AS acquired",
                (f"extraction/{scope_id}",),
            ).fetchone()["acquired"]
            if not acquired:
                return {"episodes": 0, "proposed": [], "skipped": "scope already processing"}
            erasure.lock_writes(conn.cursor())
            return self._process_scope(scope_id, conn)

    def _process_scope(self, scope_id: str, conn) -> dict:
        cur = conn.cursor()
        days = retention.settings_from_env().raw_episode_days
        batch_limit = MAX_SOURCES if isinstance(self.extractor, OpenAIExtractor) else None
        episodes = cur.execute(
            "SELECT e.* FROM episodes e"
            f" WHERE e.scope_id = %s AND {_OWED_EPISODE}"
            " ORDER BY e.occurred_at, e.id LIMIT %s",
            (scope_id, days, days, batch_limit),
        ).fetchall()
        scope = cur.execute("SELECT * FROM scopes WHERE id=%s", (scope_id,)).fetchone()
        agent = self._responsible_agent(cur, scope_id)
        project = scopes.flow_project_scope(cur, scope_id)

        result: dict = {"episodes": len(episodes), "proposed": []}
        if not episodes:
            return result  # another run or an erasure already drained this scope
        # Re-screen legacy excerpts written before production intake screening.
        # Receipt these skips so a sensitive row cannot starve the next batch.
        batch = episodes
        if self.settings.is_production:
            episodes = [e for e in batch if pii.screen_raw_content(
                self.svc.analyzer, e["content"]
            ) is not None]
        if not episodes:
            result["skipped"] = "sensitive excerpts omitted"
        elif agent is None:
            # No agent is enrolled to write here: nothing may be learned
            # (default deny); receipts still commit — these episodes
            # are not owed a retry.
            result["skipped"] = "no writer_agent enrolled in the scope chain"
        else:
            participants = tuple(
                sorted({e["author"] for e in episodes if e["author"] and e["author"].startswith("user:")})
            )
            # Candidates default to the narrow source scope (route: source);
            # the paths their source episodes touched are aggregated onto the
            # flow so the write records a module hint (issue #15). Narrow by
            # default — reinforcement, not this tag, decides mr→module
            # promotion (doc 03 §4). The module tag is a hint, not a router.
            touched: list[str] = []
            for e in episodes:
                ref = e["external_ref"] if isinstance(e["external_ref"], dict) else {}
                for p in ref.get("paths") or []:
                    if p and p not in touched:
                        touched.append(p)
            flow = Flow(surface=scope["surface"], container=scope_id,
                        participants=participants, session_id=f"extraction:{scope_id}",
                        project=project, touched_paths=tuple(touched))
            for cand in self.extractor.extract(episodes):
                verdict = self.svc.remember(
                    Principal(agent), flow,
                    content=cand.content, kind=cand.kind, origin_kind="agent_observed",
                    subjects=list(cand.subjects), categories=list(cand.categories),
                    justification=cand.justification,
                    source_episode_ids=list(cand.source_episode_ids), _connection=conn,
                )
                result["proposed"].append(
                    {"content": cand.content, "decision": verdict["decision"],
                     "memory_id": verdict.get("memory_id")}
                )
        conn.cursor().execute(
            "INSERT INTO extraction_state (scope_id, processed_through, last_run_at)"
            " VALUES (%s, %s, now())"
            " ON CONFLICT (scope_id) DO UPDATE"
            " SET processed_through = greatest(extraction_state.processed_through,"
            " excluded.processed_through), last_run_at = now()",
            (scope_id, max(e["recorded_at"] for e in batch)),
        )
        cur.executemany(
            "INSERT INTO extraction_receipts (episode_id, extractor_version) VALUES (%s,%s)",
            [(e["id"], self.extractor.version) for e in batch],
        )
        return result

    def _responsible_agent(self, cur, scope_id: str) -> str | None:
        """The agent the extraction acts as: the nearest writer_agent
        enrollment walking up the scope chain (deterministic: first by
        name on ties)."""
        row = cur.execute(
            """
            WITH RECURSIVE up AS (
                SELECT s.*, 0 AS depth FROM scopes s WHERE s.id = %s
                UNION ALL
                SELECT p.*, up.depth + 1 FROM scopes p JOIN up ON p.id = up.parent_scope_id
            )
            SELECT r.principal FROM scope_relations r JOIN up ON up.id = r.scope_id
            WHERE r.relation = 'writer_agent' AND r.principal LIKE 'agent:%%'
            ORDER BY up.depth, r.principal LIMIT 1
            """,
            (scope_id,),
        ).fetchone()
        return row["principal"] if row else None


def main() -> None:
    from .worker import main as run_worker

    run_worker(once="extraction")
