"""Regression coverage for independent extraction and reflection scope work."""

from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from conftest import SAGE_FOR_DANA, SYSTEM

from memoramum.consolidator import Consolidator, ReflectionCandidate
from memoramum.extraction import ExtractionWorker, MarkerExtractor
from memoramum.principals import Flow


def create_scope(svc, label):
    scope = f"channel/{label}-{uuid4().hex}"
    svc.create_scope(SYSTEM, scope_id=scope, family="container",
                     parent_scope_id="workspace/T024B", surface="slack")
    svc.set_relation(SYSTEM, scope, "member", "user:dana")
    svc.set_relation(SYSTEM, scope, "writer_agent", "agent:sage")
    return scope


def episode(svc, scope):
    return svc.register_episode(
        SYSTEM, scope_id=scope, source_kind="slack_message", external_ref={},
        content="reminder: record the release outcome", author="user:dana",
        occurred_at=datetime.now(UTC) - timedelta(hours=5),
    )


def test_due_scopes_exclude_past_due_excerpts(svc, pool, monkeypatch):
    scope = create_scope(svc, "past-due")
    ep = episode(svc, scope)
    monkeypatch.setenv("MEMORAMUM_RAW_EPISODE_RETENTION_DAYS", "1")
    with pool.connection() as conn:
        conn.execute("UPDATE episodes SET recorded_at = now() - interval '2 days' WHERE id = %s",
                     (ep["id"],))
    worker = ExtractionWorker(svc)
    assert worker.run(only_scopes=[scope]) == {}
    episode(svc, scope)
    assert worker.run(only_scopes=[scope])[scope]["episodes"] == 1
    assert worker.run(only_scopes=[scope]) == {}


def test_one_failing_extraction_scope_does_not_starve_later_scopes(svc, pool):
    failed_scope = create_scope(svc, "aaa-failing")
    healthy_scope = create_scope(svc, "zzz-healthy")
    failed = episode(svc, failed_scope)
    healthy = episode(svc, healthy_scope)

    class SelectiveExtractor(MarkerExtractor):
        def extract(self, episodes):
            if episodes[0]["scope_id"] == failed_scope:
                raise RuntimeError("model rejected this scope")
            return super().extract(episodes)

    worker = ExtractionWorker(svc)
    worker.extractor = SelectiveExtractor()
    with pytest.raises(RuntimeError, match="model rejected this scope"):
        worker.run(only_scopes=[failed_scope, healthy_scope])
    with pool.connection() as conn:
        receipts = conn.execute(
            "SELECT episode_id FROM extraction_receipts WHERE episode_id=ANY(%s::uuid[])",
            ([failed["id"], healthy["id"]],),
        ).fetchall()
    assert [str(row["episode_id"]) for row in receipts] == [str(healthy["id"])]


def test_repeated_reflection_keeps_one_confirmation_for_the_same_evidence(svc, pool):
    scope = create_scope(svc, "reflection")
    flow = Flow(surface="slack", container=scope, session_id=scope)
    for n in range(svc.settings.reflection_min_cluster):
        svc.remember(SAGE_FOR_DANA, flow, content=f"Recorded release outcome number {n}",
                     kind="episodic", origin_kind="explicit_user_ask")

    class ProceduralReflector:
        version = "procedural-test"

        def reflect(self, memories):
            if memories[0]["scope_id"] != scope:
                return []
            return [ReflectionCandidate(
                kind="procedural", content="Record the outcome before closing the release",
                source_memory_ids=tuple(str(row["id"]) for row in reversed(memories)),
            )]

    consolidator = Consolidator(svc)
    consolidator.reflector = ProceduralReflector()
    first = consolidator.reflect(datetime.now(UTC))
    assert next(row for row in first if row["scope_id"] == scope)["decision"] == "ask"
    assert not any(row["scope_id"] == scope for row in consolidator.reflect(datetime.now(UTC)))
    with pool.connection() as conn:
        count = conn.execute(
            "SELECT count(*) AS n FROM pending_actions WHERE source_scope_id=%s", (scope,),
        ).fetchone()["n"]
    assert count == 1


def test_reflection_failure_preserves_ttl_and_hygiene(svc, pool):
    scope = create_scope(svc, "reflection-failure")
    flow = Flow(surface="slack", container=scope, session_id=scope)
    for n in range(svc.settings.reflection_min_cluster):
        svc.remember(SAGE_FOR_DANA, flow, content=f"Episode with evidence number {n}",
                     kind="episodic", origin_kind="explicit_user_ask")
    expired = svc.remember(SAGE_FOR_DANA, flow, content="Expired release detail",
                           kind="semantic", origin_kind="explicit_user_ask")["memory_id"]
    ghost = svc.remember(SAGE_FOR_DANA, flow, content="Ghost awaiting cleanup",
                         kind="semantic", origin_kind="explicit_user_ask")["memory_id"]
    with pool.connection() as conn:
        conn.execute("UPDATE memories SET expires_at=now()-interval '1 second' WHERE id=%s", (expired,))
        conn.execute("UPDATE memories SET status='tombstoned' WHERE id=%s", (ghost,))

    class FailingReflector:
        version = "failed-test"

        def reflect(self, memories):
            raise RuntimeError("model unavailable")

    consolidator = Consolidator(svc)
    consolidator.reflector = FailingReflector()
    with pytest.raises(RuntimeError, match="model unavailable"):
        consolidator.run(datetime.now(UTC))

    assert svc.get_memory(SYSTEM, expired)["status"] == "archived"
    assert svc.get_memory(SYSTEM, ghost)["content"] == ""


def test_reflection_retry_does_not_reinforce_output_from_a_committed_scope(svc, pool):
    first_scope = create_scope(svc, "aaa-committed-reflection")
    second_scope = create_scope(svc, "zzz-interrupted-reflection")
    content = "Consolidated release detail from repeated evidence"
    for scope in (first_scope, second_scope):
        flow = Flow(surface="slack", container=scope, session_id=scope)
        for n in range(svc.settings.reflection_min_cluster):
            svc.remember(SAGE_FOR_DANA, flow, content=f"Recorded release evidence {n}",
                         kind="episodic", origin_kind="explicit_user_ask")

    class InterruptedReflector:
        version = "interrupted-test"
        interrupted = True

        def reflect(self, memories):
            scope = memories[0]["scope_id"]
            if scope == second_scope and self.interrupted:
                raise RuntimeError("later scope interrupted")
            if scope != first_scope:
                return []
            return [ReflectionCandidate(
                kind="semantic", content=content,
                source_memory_ids=tuple(str(row["id"]) for row in memories),
            )]

    consolidator = Consolidator(svc)
    consolidator.reflector = InterruptedReflector()
    with pytest.raises(RuntimeError, match="later scope interrupted"):
        consolidator.reflect(datetime.now(UTC))

    def outputs():
        with pool.connection() as conn:
            return conn.execute(
                "SELECT id, strength FROM memories WHERE scope_id=%s AND content=%s",
                (first_scope, content),
            ).fetchall()

    initial = outputs()
    assert len(initial) == 1
    consolidator.reflector.interrupted = False
    consolidator.reflect(datetime.now(UTC))
    assert outputs() == initial
