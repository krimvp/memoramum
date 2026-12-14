"""Lifecycle rules (doc 03): reinforcement, staged→active promotion, decay
(the retention R that recall scores by and the sweeps archive on), and the
contradiction judge.

This module holds the rules and the transitions that enact them. Every
lifecycle change (promote, reinforce, supersede, deprecate, archive,
reject, forget, tombstone) is one function here that writes the row and
appends its event together, so no caller can make a change the log does
not see. The service (write path, review, `memory_reinforce`) and the
consolidator (batch jobs, doc 07 §2) decide when a transition runs.

Judging whether two memories state conflicting facts is LLM-shaped
work; like the embedder, it hides behind a one-method interface with
deterministic local implementations for dev and tests. The System One
judge (`jev`, ADR-0019) is the model judge behind the same seam.
"""

from __future__ import annotations

import json
import logging
import math
import os
import re
import threading
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from typing import Any, Protocol

from . import events, source_access
from .principals import Principal

log = logging.getLogger(__name__)

# Strength increments per reinforcement signal (doc 03 §5): useful
# retrieval +1, re-observation +2, explicit confirm +5. Reinforcement also
# resets t (last_accessed_at).
REINFORCEMENT = {"useful": 1.0, "re_observation": 2.0, "confirm": 5.0}

# Signals agents may send through memory_reinforce (doc 04 §1). The others
# are system-derived: re_observation on the write path, confirm by humans.
AGENT_SIGNALS = ("useful", "wrong")


def normalize(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip().lower()


# ---------- birth (doc 03 §2) ----------

ENTRY_STATUS = {
    "explicit_user_ask": "active",
    "llm_inferred": "staged",
    "agent_observed": "staged",
    "consolidated": "active",
    "imported": "staged",
}


def entry_status(origin_kind: str, decision: str, input_statuses=()) -> str:
    """The tier a new memory enters at: its origin's, when policy allows;
    staged otherwise. Consolidated output also inherits the weakest input
    tier, so one staged input makes it staged."""
    if origin_kind == "consolidated" and "staged" in input_statuses:
        return "staged"
    return ENTRY_STATUS[origin_kind] if decision == "allow" else "staged"


# ---------- decay (doc 03 §5) ----------

def retention(row: dict[str, Any], settings, now: datetime | None = None) -> float:
    """R = exp(-t/S); invariants are exempt (R ≡ 1). Kind-specific time
    constants: episodic ~4× faster than semantic, procedural ~4× slower."""
    if row["status"] == "invariant":
        return 1.0
    now = now or datetime.now(timezone.utc)
    t_days = max((now - row["last_accessed_at"]).total_seconds() / 86400.0, 0.0)
    factor = settings.decay_kind_factor.get(row["kind"], 1.0)
    s_days = row["strength"] * settings.decay_base_days * factor
    return math.exp(-t_days / s_days)


# ---------- the contradiction judge ----------

class Judge(Protocol):
    def judge(self, new_content: str, old_content: str) -> str:
        """'duplicate' | 'contradiction' | 'unrelated'."""
        ...


class ExactJudge:
    """Default: duplicates on normalized equality, never a contradiction.
    Without a model, write-time contradiction detection stays off; the
    'wrong' reinforcement signal and the review queue remain the paths in."""

    def judge(self, new_content: str, old_content: str) -> str:
        return "duplicate" if normalize(new_content) == normalize(old_content) else "unrelated"


class OverlapJudge:
    """Deterministic dev/test stand-in (the HashEmbedder of judges): two
    distinct statements about mostly the same tokens are treated as
    conflicting claims. No semantics — overlap only; do not deploy."""

    threshold = 0.5

    def judge(self, new_content: str, old_content: str) -> str:
        a, b = normalize(new_content), normalize(old_content)
        if a == b:
            return "duplicate"
        ta, tb = set(a.split()), set(b.split())
        if not ta or not tb:
            return "unrelated"
        overlap = len(ta & tb) / min(len(ta), len(tb))
        return "contradiction" if overlap >= self.threshold else "unrelated"


JEV_URL = "https://api.typesafe.ai/v1/systemone"
JEV_MODEL = "jev-latest"
JEV_KEY_VAR = "TYPESAFE_API_KEY"
JEV_TIMEOUT_SECONDS = 10
# The verdict must reach this confidence before it counts. A false
# contradiction supersedes a good memory (invisible until someone misses
# it); a missed one only delays supersession — the consolidator, the
# 'wrong' signal and the review queue remain the paths in. Asymmetric
# harm, so the gate is high.
JEV_CONFIDENCE_GATE = 0.8

# The one question, in doc 03 §3's terms. `unrelated` is the safe default:
# it is what every fault and every under-confident answer becomes.
JEV_CRITERIA = {
    "duplicate": "Both memories state the same fact; the new memory only restates "
                 "the old one (same subject, same claim), possibly in other words.",
    "contradiction": "Both memories are about the same subject and both cannot hold "
                     "at once; if the new memory is true, the old memory is no "
                     "longer true and the new one supersedes it.",
    "unrelated": "The new memory states a different fact: another subject, or a "
                 "claim that can hold together with the old one.",
}
JEV_INSTRUCTIONS = (
    "Two memories of an AI agent about a team or a person. Compare new_memory "
    "with old_memory: does the new memory restate the old one, contradict it, "
    "or state a different fact?"
)


class JevJudge:
    """The System One judge (ADR-0019): one `choice` question over the pair,
    answered with calibrated probabilities instead of a written verdict.
    Fails closed — no key stops the service at startup; a fault or an
    answer below JEV_CONFIDENCE_GATE is 'unrelated', so the write continues
    exactly as with the exact judge. The evidence of the last verdict on
    this thread (probabilities, confidence, model id, usage) is kept in
    `last_evidence` so the write path can record it (PROPOSE details)."""

    def __init__(self, api_key: str, url: str = JEV_URL):
        self.api_key = api_key
        self.url = url
        self._local = threading.local()

    @property
    def last_evidence(self) -> dict[str, Any] | None:
        return getattr(self._local, "evidence", None)

    def judge(self, new_content: str, old_content: str) -> str:
        self._local.evidence = None
        body = json.dumps({
            "model": JEV_MODEL,
            "state": {"old_memory": old_content, "new_memory": new_content},
            "questions": {"relation": {"type": "choice", "instructions": JEV_INSTRUCTIONS,
                                       "criteria": JEV_CRITERIA}},
        }).encode()
        req = urllib.request.Request(
            self.url, data=body, method="POST",
            headers={"Authorization": f"Bearer {self.api_key}",
                     "Content-Type": "application/json"},
        )
        try:
            with urllib.request.urlopen(req, timeout=JEV_TIMEOUT_SECONDS) as resp:
                answer = parse_jev_answer(json.loads(resp.read()))
        except (urllib.error.URLError, TimeoutError, OSError, ValueError) as e:
            # URLError covers HTTPError (401/422/429/529); ValueError covers
            # bad JSON and every schema mismatch parse_jev_answer raises.
            log.warning("jev judge unavailable, verdict falls to 'unrelated' (%s)", type(e).__name__)
            return "unrelated"
        self._local.evidence = answer
        if answer["confidence"] < JEV_CONFIDENCE_GATE:
            return "unrelated"
        return answer["choice"]


def parse_jev_answer(data: Any) -> dict[str, Any]:
    """Explicit shape check of the System One response; ValueError on any
    mismatch. Returns the evidence record: choice, confidence,
    probabilities, model, usage."""
    if not isinstance(data, dict) or not isinstance(data.get("answers"), dict):
        raise ValueError("response has no 'answers' object")
    ans = data["answers"].get("relation")
    if not isinstance(ans, dict) or ans.get("type") != "choice":
        raise ValueError("answer 'relation' is not a choice answer")
    choice, confidence, probs = ans.get("choice"), ans.get("confidence"), ans.get("probabilities")
    if not isinstance(choice, str) or choice not in JEV_CRITERIA:
        raise ValueError(f"unknown choice {choice!r}")
    if not _is_probability(confidence):
        raise ValueError(f"confidence {confidence!r} is not a probability")
    if (not isinstance(probs, dict) or set(probs) != set(JEV_CRITERIA)
            or not all(_is_probability(v) for v in probs.values())):
        raise ValueError("probabilities do not cover exactly the three criteria")
    model, usage = data.get("model"), data.get("usage")
    if not isinstance(model, str) or not model:
        raise ValueError("response names no model")
    if not isinstance(usage, dict):
        raise ValueError("response has no usage")
    return {"judge": "jev", "choice": choice, "confidence": float(confidence),
            "probabilities": {k: float(v) for k, v in probs.items()},
            "model": model, "usage": usage}


def _is_probability(v: Any) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool) and 0.0 <= v <= 1.0


def make_judge(name: str) -> Judge:
    if name == "exact":
        return ExactJudge()
    if name == "overlap":
        return OverlapJudge()
    if name == "jev":
        key = os.environ.get(JEV_KEY_VAR, "").strip()
        if not key:
            raise ValueError(f"judge 'jev' needs the {JEV_KEY_VAR} environment variable")
        return JevJudge(key)
    raise ValueError(f"unknown judge {name!r} (expected 'exact', 'overlap' or 'jev')")


# ---------- supersede vs hold (doc 03 §3, invariant: staged input can
# ---------- never supersede active memories) ----------

def must_hold(new_status: str, new_trust: float, old: dict[str, Any]) -> bool:
    """True when a contradiction is held for review instead of auto-
    superseding: invariants only change by explicit privileged action, and
    staged/lower-trust claims cannot assassinate active memories
    (doc 06 §3)."""
    if old["status"] == "invariant":
        return True
    if old["status"] == "active":
        return new_status == "staged" or new_trust < old["trust_score"]
    return False


# ---------- the promotion rule (doc 03 §4) ----------

def promotion_due(cur, mem: dict[str, Any], settings, now: datetime | None = None) -> bool:
    """Default rule: promote on (re-observations ≥ 1) OR (useful
    retrievals ≥ 2) OR explicit confirm, with a floor of 3 days in staging
    for agent_observed memories from non-member authors. A memory with an
    unresolved contradiction never rule-promotes ("no contradiction" is
    part of every earned path)."""
    if mem["status"] != "staged":
        return False
    now = now or datetime.now(timezone.utc)
    if cur.execute(
        "SELECT 1 FROM quarantine_items WHERE memory_id=%s AND resolved_at IS NULL LIMIT 1",
        (mem["id"],),
    ).fetchone():
        return False

    unresolved = cur.execute(
        "SELECT 1 FROM contradiction_queue WHERE resolved_at IS NULL"
        " AND (challenger_id=%s OR contradicted_id=%s) LIMIT 1",
        (mem["id"], mem["id"]),
    ).fetchone()
    if unresolved:
        return False

    counts = {
        r["signal"]: r["n"]
        for r in cur.execute(
            "SELECT details->>'signal' AS signal, count(*) AS n FROM memory_events"
            " WHERE memory_id=%s AND action='REINFORCE' GROUP BY 1",
            (mem["id"],),
        ).fetchall()
    }
    confirmed = cur.execute(
        "SELECT 1 FROM memory_events WHERE memory_id=%s AND action='CONFIRM' LIMIT 1",
        (mem["id"],),
    ).fetchone()
    earned = (
        counts.get("re_observation", 0) >= settings.promote_reobservations
        or counts.get("useful", 0) >= settings.promote_useful_retrievals
        or confirmed is not None
    )
    if not earned and settings.promote_tenure_days is not None:
        # Unchallenged tenure (optional, off by default): N days staged
        # with ≥1 retrieval and no contradiction.
        earned = (
            mem["access_count"] >= 1
            and now - mem["recorded_at"] >= timedelta(days=settings.promote_tenure_days)
        )
    if not earned:
        return False
    if confirmed is None and _floor_applies(cur, mem):
        return now - mem["recorded_at"] >= timedelta(days=settings.promote_floor_days)
    return True


def _floor_applies(cur, mem: dict[str, Any]) -> bool:
    """agent_observed memories whose source authors are not members of the
    memory's scope (or an ancestor) wait out the staging floor."""
    prov = cur.execute(
        "SELECT origin_kind FROM memory_provenance WHERE memory_id=%s", (mem["id"],)
    ).fetchone()
    if prov is None or prov["origin_kind"] != "agent_observed":
        return False
    authors = [
        r["author"]
        for r in cur.execute(
            "SELECT DISTINCT e.author FROM memory_derivations d"
            " JOIN episodes e ON e.id = d.source_id"
            " WHERE d.memory_id=%s AND d.source_type='episode' AND e.author IS NOT NULL",
            (mem["id"],),
        ).fetchall()
    ]
    if not authors:
        return True  # unattributed sources: treat as non-member (cautious)
    member = cur.execute(
        """
        WITH RECURSIVE up AS (
            SELECT s.* FROM scopes s WHERE s.id = %s
            UNION ALL
            SELECT p.* FROM scopes p JOIN up ON p.id = up.parent_scope_id
        )
        SELECT 1 FROM scope_relations r JOIN up ON up.id = r.scope_id
        WHERE r.relation IN ('member','owner') AND r.principal = ANY(%s) LIMIT 1
        """,
        (mem["scope_id"], authors),
    ).fetchone()
    return member is None


# ---------- re-observation and supersession inputs (doc 03 §3–4) ----------

def find_duplicate(cur, chain: list[str], content: str, *,
                   read_filter: tuple[str, list]) -> dict[str, Any] | None:
    """An existing live memory in the chain with the same normalized
    content; the narrowest scope wins. The SQL spells `normalize`."""
    if not chain:
        return None
    return cur.execute(
        "SELECT m.* FROM memories m WHERE m.scope_id = ANY(%s)"
        " AND m.status IN ('staged','active','invariant') AND m.invalid_at IS NULL"
        " AND (m.expires_at IS NULL OR m.expires_at > now())"
        f" AND ({read_filter[0]})"
        " AND lower(btrim(regexp_replace(content, '\\s+', ' ', 'g'))) = %s"
        " ORDER BY array_position(%s::text[], scope_id) LIMIT 1",
        (chain, *read_filter[1], normalize(content), chain),
    ).fetchone()


def evidence_time(cur, episode_ids: list[str]) -> datetime:
    """invalid_at default: the new evidence's occurred_at (doc 03 §3)."""
    if episode_ids:
        row = cur.execute(
            "SELECT max(occurred_at) AS t FROM episodes WHERE id = ANY(%s::uuid[])",
            (episode_ids,),
        ).fetchone()
        if row["t"] is not None:
            return row["t"]
    return datetime.now(timezone.utc)


# ---------- re-observation independence (doc 03 §4) ----------

def independent_evidence(cur, memory_id: str, new_episode_ids: list[str]) -> bool:
    """A re-observation counts only from an independent episode: a
    different author or a different day than the evidence already backing
    the memory."""
    if not new_episode_ids:
        return False
    known = cur.execute(
        "SELECT e.author, e.occurred_at::date AS day FROM memory_derivations d"
        " JOIN episodes e ON e.id = d.source_id"
        " WHERE d.memory_id=%s AND d.source_type='episode'",
        (memory_id,),
    ).fetchall()
    authors = {r["author"] for r in known}
    days = {r["day"] for r in known}
    fresh = cur.execute(
        "SELECT author, occurred_at::date AS day FROM episodes WHERE id = ANY(%s::uuid[])",
        (new_episode_ids,),
    ).fetchall()
    return any(r["author"] not in authors or r["day"] not in days for r in fresh)


# ---------- the transitions (doc 03 §1–6) ----------
#
# Every change to a memory's lifecycle state is one function here that
# makes the change and appends its event in the same transaction
# (ADR-0006: every change is recorded). Callers decide *whether* a
# transition happens; none of them writes the row or the event itself.

# Micro-run promotions (doc 07 §2: "event-triggered micro-runs") act as the
# consolidator even when they fire inline on the write path.
CONSOLIDATOR = Principal("system:consolidator")


def _record(cur, settings, principal: Principal, action: str, mem: dict[str, Any],
            details: dict[str, Any]) -> None:
    events.append(
        cur, actor=principal.actor, on_behalf_of=principal.on_behalf_of, action=action,
        memory_id=str(mem["id"]), scope_id=mem["scope_id"], details=details,
        hash_chain_families=settings.hash_chain_families,
    )


def _live_row(cur, mem: dict[str, Any]) -> dict[str, Any] | None:
    """Lock and refresh caller snapshots; a hard erasure is terminal."""
    row = cur.execute("SELECT * FROM memories WHERE id=%s FOR UPDATE", (mem["id"],)).fetchone()
    return row if row is not None and row["status"] != "tombstoned" else None


def reinforce(cur, settings, principal: Principal, mem: dict[str, Any], signal: str,
              details: dict[str, Any]) -> None:
    """One reinforcement signal (doc 03 §5). `useful` and `re_observation`
    raise strength and reset t (REINFORCE); `confirm` also lifts confidence
    and is the human's CONFIRM; `wrong` lowers confidence and queues
    contradiction review — doubt is a review item, not a forget power."""
    mem = _live_row(cur, mem)
    if mem is None:
        return
    if signal == "wrong":
        cur.execute(
            "UPDATE memories SET confidence = greatest(0.05, confidence - 0.2) WHERE id=%s",
            (mem["id"],),
        )
        cur.execute(
            "INSERT INTO contradiction_queue (contradicted_id, queued_by) VALUES (%s,%s)",
            (mem["id"], principal.actor),
        )
        _record(cur, settings, principal, "REINFORCE", mem,
                {**details, "queued": "contradiction_review"})
    elif signal == "confirm":
        cur.execute(
            "UPDATE memories SET strength = strength + %s,"
            " confidence = greatest(confidence, 0.9), last_accessed_at = now()"
            " WHERE id=%s",
            (REINFORCEMENT["confirm"], mem["id"]),
        )
        _record(cur, settings, principal, "CONFIRM", mem, details)
    else:
        cur.execute(
            "UPDATE memories SET strength = strength + %s, last_accessed_at = now()"
            " WHERE id=%s",
            (REINFORCEMENT[signal], mem["id"]),
        )
        _record(cur, settings, principal, "REINFORCE", mem, details)


def reobserve(cur, settings, principal: Principal, flow, dup: dict[str, Any], *,
              confirm: bool, episode_ids: list[str]) -> tuple[str, str] | None:
    """A write that restates a known memory reinforces it (doc 03 §4): an
    explicit ask confirms it; anything else is a re-observation, counted
    only from an independent episode. Returns (signal, status after), or
    None when nothing counted."""
    dup = _live_row(cur, dup)
    if dup is None:
        return None
    dup_id = str(dup["id"])
    if not confirm and not independent_evidence(cur, dup_id, episode_ids):
        return None
    for eid in episode_ids:  # reinforcement events name their episodes (doc 06 §3)
        cur.execute(
            "INSERT INTO memory_derivations (memory_id, source_type, source_id)"
            " VALUES (%s,'episode',%s) ON CONFLICT DO NOTHING",
            (dup_id, eid),
        )
    source_access.inherit(cur, dup_id, episodes=episode_ids)
    signal = "confirm" if confirm else "re_observation"
    reinforce(cur, settings, principal, dup, signal,
              {"signal": signal, "episodes": episode_ids,
               "surface": flow.surface, "session": flow.session_id})
    status = dup["status"]
    if status == "staged" and maybe_promote(cur, settings, dup_id):
        status = "active"
    return signal, status


def promote(cur, settings, principal: Principal, mem: dict[str, Any]) -> None:
    changed = cur.execute(
        "UPDATE memories SET status='active' WHERE id=%s AND status='staged' RETURNING id",
        (mem["id"],),
    ).fetchone()
    if changed is None:
        return
    _record(cur, settings, principal, "PROMOTE_STATUS", mem,
            {"from": mem["status"], "to": "active"})


def maybe_promote(cur, settings, memory_id: str) -> bool:
    """Micro-run of the consolidator's status-promotion job
    (doc 07 §2: event-triggered micro-runs on reinforcement)."""
    mem = cur.execute("SELECT * FROM memories WHERE id=%s FOR UPDATE", (memory_id,)).fetchone()
    if mem is None or not promotion_due(cur, mem, settings):
        return False
    promote(cur, settings, CONSOLIDATOR, mem)
    return True


def archive(cur, settings, principal: Principal, mem: dict[str, Any], reason: str) -> None:
    changed = cur.execute(
        "UPDATE memories SET status='archived' WHERE id=%s AND status=%s"
        " AND status NOT IN ('archived','tombstoned') RETURNING id",
        (mem["id"], mem["status"]),
    ).fetchone()
    if changed is None:
        return
    _record(cur, settings, principal, "ARCHIVE", mem, {"from": mem["status"], "reason": reason})


def reject(cur, settings, principal: Principal, mem: dict[str, Any],
           details: dict[str, Any]) -> None:
    """A human turns a staged memory down (doc 03 §4): it leaves to archive."""
    changed = cur.execute(
        "UPDATE memories SET status='archived' WHERE id=%s AND status=%s"
        " AND status NOT IN ('archived','tombstoned') RETURNING id",
        (mem["id"], mem["status"]),
    ).fetchone()
    if changed is None:
        return
    _record(cur, settings, principal, "REJECT", mem, details)


def supersede(cur, settings, principal: Principal, old: dict[str, Any], *,
              successor_id: str, invalid_at: datetime) -> None:
    """Close the validity window and link the successor (doc 03 §3):
    content is never edited on contradiction (ADR-0001)."""
    old = _live_row(cur, old)
    if old is None:
        return
    old_id = str(old["id"])
    cur.execute(
        "UPDATE memories SET status='deprecated', invalid_at=%s, superseded_by=%s"
        " WHERE id=%s",
        (invalid_at, successor_id, old_id),
    )
    cur.execute(  # the successor derives from the contradicted memory too
        "INSERT INTO memory_derivations (memory_id, source_type, source_id)"
        " VALUES (%s,'memory',%s) ON CONFLICT DO NOTHING",
        (successor_id, old_id),
    )
    source_access.inherit(cur, successor_id, parents=[old_id])
    _record(cur, settings, principal, "SUPERSEDE", old,
            {"superseded_by": successor_id, "invalid_at": invalid_at.isoformat()})


def close_validity(cur, settings, principal: Principal, mem: dict[str, Any], *,
                   invalid_at: datetime, details: dict[str, Any]) -> None:
    """keep_both (doc 07 §2): the memory stays active but describes a fact
    that ended (doc 03 preamble), so it leaves current recall."""
    mem = _live_row(cur, mem)
    if mem is None:
        return
    cur.execute("UPDATE memories SET invalid_at=%s WHERE id=%s", (invalid_at, mem["id"]))
    _record(cur, settings, principal, "CONFIRM", mem,
            {**details, "invalid_at": invalid_at.isoformat()})


def deprecate(cur, settings, principal: Principal, mem: dict[str, Any], *,
              successor_id: str) -> None:
    """A duplicate merged into a consolidated successor (doc 07 §2)."""
    mem = _live_row(cur, mem)
    if mem is None:
        return
    cur.execute(
        "UPDATE memories SET status='deprecated', superseded_by=%s WHERE id=%s",
        (successor_id, mem["id"]),
    )
    _record(cur, settings, principal, "DEPRECATE", mem, {"merged_into": successor_id})


def forget(cur, settings, principal: Principal, mem: dict[str, Any], *, mode: str,
           reason: str, via: str | None = None) -> str:
    """memory_forget enacted (doc 03 §6): FORGET is the intent event; then
    archive, or tombstone. Returns the status the memory ends in."""
    mem = _live_row(cur, mem)
    if mem is None:
        return "tombstoned"
    details = {"mode": mode, "reason": reason, "from": mem["status"]}
    if via:
        details["via"] = via
    _record(cur, settings, principal, "FORGET", mem, details)
    if mode == "tombstone":
        tombstone(cur, settings, principal, mem, reason=reason or "user forget")
        return "tombstoned"
    cur.execute("UPDATE memories SET status='archived' WHERE id=%s", (mem["id"],))
    return "archived"


# ---------- the tombstone (doc 03 §6, doc 06 §2) ----------

def tombstone(cur, settings, principal: Principal, mem: dict[str, Any], **details) -> None:
    """Hard forget: content, embedding and (via the generated column) tsv
    physically go; a content-free TOMBSTONE event keeps the audit chain
    intact. `details` names why (a reason, or an erasure's legal basis)."""
    changed = cur.execute(
        "UPDATE memories SET status='tombstoned', content='', content_embedding=NULL"
        " WHERE id=%s AND (status <> 'tombstoned' OR content <> ''"
        " OR content_embedding IS NOT NULL) RETURNING id",
        (mem["id"],),
    ).fetchone()
    cur.execute("UPDATE memory_provenance SET justification='' WHERE memory_id=%s"
                " AND justification <> ''", (mem["id"],))
    cur.execute("UPDATE contradiction_queue SET note=NULL WHERE note IS NOT NULL"
                " AND (challenger_id=%s OR contradicted_id=%s)", (mem["id"], mem["id"]))
    cur.execute("UPDATE quarantine_items SET note=NULL WHERE memory_id=%s AND note IS NOT NULL",
                (mem["id"],))
    if changed is None:
        return
    _record(cur, settings, principal, "TOMBSTONE", mem, {"from": mem["status"], **details})


def repair_ghosts(cur, settings, principal: Principal) -> list[str]:
    """Orphan/ghost-vector verification after erasures (doc 06 §2): a
    tombstone with content or a vector left behind is a bug — repair it
    and leave the repair on the record."""
    ghosts = cur.execute(
        "UPDATE memories SET content='', content_embedding=NULL"
        " WHERE status='tombstoned' AND (content <> '' OR content_embedding IS NOT NULL)"
        " RETURNING id, scope_id",
    ).fetchall()
    for g in ghosts:
        _record(cur, settings, principal, "TOMBSTONE", g,
                {"repair": True, "reason": "ghost content/vector found by hygiene"})
    return [str(g["id"]) for g in ghosts]
