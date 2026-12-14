"""Regressions for background jobs, hard erasure and audit integrity."""

import json
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from threading import Event
from uuid import uuid4

import pytest
from conftest import ADMIN, DANA, SAGE_FOR_DANA, SYSTEM, TEST_DB

from memoramum import events, lifecycle
from memoramum.config import Settings
from memoramum.consolidator import Consolidator
from memoramum.extraction import ExtractionWorker, MarkerExtractor
from memoramum.principals import Flow
from memoramum.service import MemoryService


@pytest.fixture
def job_scope(svc):
    scope = f"channel/jobs-{uuid4().hex}"
    svc.create_scope(SYSTEM, scope_id=scope, family="container",
                     parent_scope_id="workspace/T024B", surface="slack")
    svc.set_relation(SYSTEM, scope, "member", "user:dana")
    svc.set_relation(SYSTEM, scope, "writer_agent", "agent:sage")
    return scope, Flow(surface="slack", container=scope, session_id="job-safety")


def episode(svc, scope):
    return svc.register_episode(
        SYSTEM, scope_id=scope, source_kind="slack_message", external_ref={},
        content="reminder: release jobs need durable checkpoints", author="user:dana",
        occurred_at=datetime.now(UTC) - timedelta(hours=1),
    )


def test_disabled_extractor_preserves_owed_episodes(svc, pool, job_scope):
    scope, _ = job_scope
    episode(svc, scope)
    disabled = MemoryService(pool, Settings(database_url=TEST_DB, embedder="hash", extractor="none"))
    assert ExtractionWorker(disabled).run(only_scopes=[scope]) == {}
    with pool.connection() as conn:
        assert conn.execute("SELECT 1 FROM extraction_state WHERE scope_id=%s", (scope,)).fetchone() is None
    assert len(ExtractionWorker(svc).run(only_scopes=[scope])[scope]["proposed"]) == 1


def test_repeated_scope_execution_is_empty_and_safe(svc, job_scope):
    scope, _ = job_scope
    episode(svc, scope)
    worker = ExtractionWorker(svc)
    assert len(worker._run_scope(scope)["proposed"]) == 1
    assert worker._run_scope(scope) == {"episodes": 0, "proposed": []}


def test_overlapping_extraction_runs_skip_busy_scope(svc, job_scope):
    scope, _ = job_scope
    episode(svc, scope)
    entered, release = Event(), Event()

    class BlockingExtractor(MarkerExtractor):
        def extract(self, episodes):
            entered.set()
            assert release.wait(10)
            return super().extract(episodes)

    first, second = ExtractionWorker(svc), ExtractionWorker(svc)
    first.extractor = BlockingExtractor()
    with ThreadPoolExecutor(max_workers=1) as executor:
        task = executor.submit(first._run_scope, scope)
        try:
            assert entered.wait(10)
            assert second._run_scope(scope)["skipped"] == "scope already processing"
        finally:
            release.set()
        assert len(task.result(timeout=10)["proposed"]) == 1
    assert second._run_scope(scope)["proposed"] == []


def test_quarantined_staged_memory_does_not_promote(svc, pool, job_scope):
    _, flow = job_scope
    mid = svc.remember(SAGE_FOR_DANA, flow, content="Quarantined earned knowledge",
                       kind="semantic", origin_kind="llm_inferred")["memory_id"]
    with pool.connection() as conn:
        cur = conn.cursor()
        row = cur.execute("SELECT * FROM memories WHERE id=%s", (mid,)).fetchone()
        lifecycle.reinforce(cur, svc.settings, DANA, row, "confirm", {"signal": "confirm"})
        request = cur.execute(
            "INSERT INTO quarantine_requests (predicate, requested_by, note)"
            " VALUES ('{}', 'system:test', 'incident') RETURNING id"
        ).fetchone()
        cur.execute("INSERT INTO quarantine_items (request_id, memory_id) VALUES (%s,%s)",
                    (request["id"], mid))
        assert not lifecycle.maybe_promote(cur, svc.settings, mid)
    assert mid not in Consolidator(svc).promote_staged(datetime.now(UTC))
    assert svc.get_memory(SYSTEM, mid)["status"] == "staged"


def test_hard_ttl_also_erases_previously_archived_memory(svc, pool, job_scope, monkeypatch):
    _, flow = job_scope
    mid = svc.remember(SAGE_FOR_DANA, flow, content="Expired archived health detail",
                       kind="semantic", origin_kind="explicit_user_ask")["memory_id"]
    with pool.connection() as conn:
        conn.execute("UPDATE memories SET status='archived', expires_at=now()-interval '1 day' WHERE id=%s", (mid,))
    monkeypatch.setattr("memoramum.consolidator.policy.expiry_mode", lambda *a, **k: "tombstone")
    first = Consolidator(svc).sweep(datetime.now(UTC))
    assert mid in first["ttl_tombstoned"]
    assert svc.get_memory(SYSTEM, mid)["content"] == ""
    assert mid not in Consolidator(svc).sweep(datetime.now(UTC))["ttl_tombstoned"]


def test_stale_transitions_cannot_revive_erased_memory(svc, pool, job_scope):
    _, flow = job_scope
    mid = svc.remember(SAGE_FOR_DANA, flow, content="Erasure must remain terminal",
                       kind="semantic", origin_kind="llm_inferred")["memory_id"]
    with pool.connection() as conn:
        cur = conn.cursor()
        stale = cur.execute("SELECT * FROM memories WHERE id=%s", (mid,)).fetchone()
        lifecycle.tombstone(cur, svc.settings, SYSTEM, stale, reason="test")
        lifecycle.promote(cur, svc.settings, SYSTEM, stale)
        lifecycle.archive(cur, svc.settings, SYSTEM, stale, "stale sweep")
        lifecycle.reject(cur, svc.settings, SYSTEM, stale, {})
        lifecycle.reinforce(cur, svc.settings, SYSTEM, stale, "confirm", {})
        lifecycle.deprecate(cur, svc.settings, SYSTEM, stale, successor_id=mid)
        lifecycle.supersede(cur, svc.settings, SYSTEM, stale, successor_id=mid,
                            invalid_at=datetime.now(UTC))
        lifecycle.close_validity(cur, svc.settings, SYSTEM, stale,
                                 invalid_at=datetime.now(UTC), details={})
        assert lifecycle.forget(cur, svc.settings, SYSTEM, stale, mode="archive", reason="test") == "tombstoned"
        lifecycle.tombstone(cur, svc.settings, SYSTEM, stale, reason="retry")
    assert svc.get_memory(SYSTEM, mid)["status"] == "tombstoned"
    assert [e["action"] for e in svc.memory_history(ADMIN, mid)].count("TOMBSTONE") == 1


def test_erasure_scrubs_and_closes_pending_candidates(svc, pool, job_scope):
    scope, _ = job_scope
    subject = f"user:erase-{uuid4().hex}"
    with pool.connection() as conn:
        pending = conn.execute(
            "INSERT INTO pending_actions (action, payload, requested_by, on_behalf_of,"
            " target_scope_id, confirmer, ask_prompt, note)"
            " VALUES ('remember',%s,'agent:sage','user:dana',%s,'flow_user','private text','private note')"
            " RETURNING id",
            (json.dumps({"subjects": [subject], "content": "private text"}), scope),
        ).fetchone()
    out = svc.request_erasure(ADMIN, subject=subject)
    assert out["attestation"]["pending_actions_scrubbed"] == 1
    with pool.connection() as conn:
        row = conn.execute("SELECT * FROM pending_actions WHERE id=%s", (pending["id"],)).fetchone()
        assert row["payload"] == {} and row["ask_prompt"] == "[erased]" and row["note"] is None
        assert row["resolved_at"] and row["approved"] is False
    with pytest.raises(ValueError, match="already resolved"):
        svc.confirm_pending(DANA, str(pending["id"]), approved=True)


def test_chain_verification_detects_predecessor_pointer_tampering(svc, pool):
    with pool.connection() as conn:
        cur = conn.cursor()
        events.append(cur, actor="system:test", action="READ", scope_id="subject:user/dana")
        assert events.verify_chain(cur, "subject:user/dana")
        cur.execute("UPDATE memory_events SET prev_hash=%s WHERE scope_id='subject:user/dana'"
                    " AND seq=(SELECT max(seq) FROM memory_events WHERE scope_id='subject:user/dana')", (b"bad",))
        assert not events.verify_chain(cur, "subject:user/dana")
        conn.rollback()


@pytest.mark.parametrize("choice", [[], {}, None, 42])
def test_judge_rejects_malformed_choice_with_schema_error(choice):
    with pytest.raises(ValueError):
        lifecycle.parse_jev_answer({"answers": {"relation": {"type": "choice", "choice": choice}}})


@pytest.mark.parametrize("source_key", ["source_episode_ids", "source_memory_ids", "memory_id"])
def test_erasure_scrubs_candidates_linked_only_by_source(svc, pool, job_scope, source_key):
    scope, flow = job_scope
    subject = f"user:source-{uuid4().hex}"
    ep = svc.register_episode(SYSTEM, scope_id=scope, source_kind="slack_message",
                              external_ref={}, content="personal data", author=subject)
    mid = svc.remember(SAGE_FOR_DANA, flow, content="Source-derived personal data",
                       kind="semantic", origin_kind="llm_inferred",
                       source_episode_ids=[ep["id"]])["memory_id"]
    source_id = str(ep["id"]) if source_key == "source_episode_ids" else mid
    payload = {source_key: source_id if source_key == "memory_id" else [source_id],
               "content": "private candidate without subject tag"}
    with pool.connection() as conn:
        row = conn.execute(
            "INSERT INTO pending_actions (action, payload, requested_by, target_scope_id, confirmer, ask_prompt)"
            " VALUES ('remember',%s,'agent:sage',%s,'flow_user','private') RETURNING id",
            (json.dumps(payload), scope),
        ).fetchone()
    svc.request_erasure(ADMIN, subject=subject)
    with pool.connection() as conn:
        pending = conn.execute("SELECT payload, resolved_at FROM pending_actions WHERE id=%s", (row["id"],)).fetchone()
        assert pending["payload"] == {} and pending["resolved_at"] is not None


def test_late_committed_episode_is_not_lost_behind_watermark(svc, pool, job_scope):
    scope, _ = job_scope
    worker = ExtractionWorker(svc)
    with pool.connection() as late:
        late_id = late.execute(
            "INSERT INTO episodes (scope_id, source_kind, external_ref, content, author, occurred_at)"
            " VALUES (%s,'slack_message','{}','reminder: late release evidence survives',"
            " 'user:dana',now()-interval '1 hour') RETURNING id", (scope,),
        ).fetchone()["id"]
        episode(svc, scope)  # newer transaction commits first
        assert worker._run_scope(scope)["episodes"] == 1
        late.commit()
    assert scope in {r["scope_id"] for r in worker.due_scopes(datetime.now(UTC))}
    assert worker._run_scope(scope)["episodes"] == 1
    with pool.connection() as conn:
        assert conn.execute("SELECT 1 FROM extraction_receipts WHERE episode_id=%s", (late_id,)).fetchone()
    assert worker._run_scope(scope)["episodes"] == 0


@pytest.mark.parametrize("decision", ["stage", "ask"])
def test_failed_extraction_batch_rolls_back_outputs_and_receipts(svc, pool, job_scope, decision):
    from memoramum.extraction import ExtractionCandidate
    from memoramum.principals import Principal

    scope, _ = job_scope
    ep = episode(svc, scope)
    writer = f"agent:atomic-{uuid4().hex}"
    svc.set_relation(SYSTEM, scope, "writer_agent", writer)
    svc.set_relation(SYSTEM, scope, "reader_agent", writer)
    svc.put_policy(Principal("user:root"), {
        "policy": "atomic-extraction", "layer": "agent", "applies_to": writer,
        "learning": {"strategies": [{"name": "atomic", "categories": ["retry_safety"],
                                       "decision": decision}]},
    })
    candidate = ExtractionCandidate(content="Atomic retry produces one output",
                                    categories=("retry_safety",), source_episode_ids=(str(ep["id"]),))

    class FaultyExtractor:
        version = "faulty-1"

        def extract(self, episodes):
            yield candidate
            raise RuntimeError("batch interrupted after its first write")

    worker = ExtractionWorker(svc)
    worker.extractor = FaultyExtractor()
    with pytest.raises(RuntimeError, match="batch interrupted"):
        worker._run_scope(scope)
    with pool.connection() as conn:
        assert conn.execute("SELECT 1 FROM extraction_receipts WHERE episode_id=%s", (ep["id"],)).fetchone() is None
        assert conn.execute("SELECT 1 FROM memories WHERE scope_id=%s", (scope,)).fetchone() is None
        assert conn.execute("SELECT 1 FROM pending_actions WHERE target_scope_id=%s", (scope,)).fetchone() is None
        assert conn.execute("SELECT 1 FROM memory_events WHERE scope_id=%s AND action='POLICY_DECISION'", (scope,)).fetchone() is None

    class RecoveredExtractor:
        version = "recovered-1"

        def extract(self, episodes):
            return [candidate]

    worker.extractor = RecoveredExtractor()
    assert worker._run_scope(scope)["proposed"][0]["decision"] == decision
    assert worker._run_scope(scope)["proposed"] == []
    with pool.connection() as conn:
        table, column = ("pending_actions", "target_scope_id") if decision == "ask" else ("memories", "scope_id")
        assert conn.execute(f"SELECT count(*) AS n FROM {table} WHERE {column}=%s", (scope,)).fetchone()["n"] == 1


def test_receipt_migration_backfills_only_watermark_covered_episodes(svc, pool, job_scope):
    from importlib.resources import files

    scope, _ = job_scope
    covered = episode(svc, scope)
    uncovered = episode(svc, scope)
    with pool.connection() as conn:
        conn.execute("UPDATE episodes SET recorded_at=recorded_at+interval '1 day' WHERE id=%s",
                     (uncovered["id"],))
        conn.execute("INSERT INTO extraction_state (scope_id, processed_through)"
                     " SELECT scope_id, recorded_at FROM episodes WHERE id=%s", (covered["id"],))
        # Exercise the actual upgrade against the old table shape. DDL and
        # backfill are rolled back to leave the surrounding test world intact.
        conn.execute("DROP TABLE extraction_receipts")
        migration = files("memoramum.migrations").joinpath("0010_extraction_receipts.sql").read_text()
        conn.execute(migration)
        rows = conn.execute("SELECT episode_id, extractor_version FROM extraction_receipts"
                            " WHERE episode_id=ANY(%s::uuid[])",
                            ([str(covered["id"]), str(uncovered["id"])],)).fetchall()
        assert [(str(row["episode_id"]), row["extractor_version"]) for row in rows] == [
            (str(covered["id"]), "legacy-watermark"),
        ]
        conn.rollback()
