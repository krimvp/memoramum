from datetime import datetime, timedelta, timezone

from conftest import ADMIN, DANA, DEPLOYS_FLOW, SAGE_FOR_DANA, SYSTEM
from memoramum import retention
from memoramum.principals import Flow


def test_as_of_uses_when_supersession_was_recorded(svc):
    scope = "channel/as-of-recorded"
    svc.create_scope(SYSTEM, scope_id=scope, family="container",
                     parent_scope_id="workspace/T024B", surface="slack")
    svc.set_relation(SYSTEM, scope, "member", DANA.actor)
    svc.set_relation(SYSTEM, scope, "member", ADMIN.actor)
    svc.set_relation(SYSTEM, scope, "writer_agent", SAGE_FOR_DANA.actor)
    flow = Flow(surface="slack", container=scope)
    original = svc.remember(
        SAGE_FOR_DANA, flow, content="Aquamarine launch protocol",
        kind="semantic", origin_kind="explicit_user_ask",
    )
    memory_id = original["memory_id"]
    recorded = datetime(2026, 1, 1, tzinfo=timezone.utc)
    changed = recorded + timedelta(days=1)
    learned = changed + timedelta(days=2)
    with svc.pool.connection() as conn:
        conn.execute(
            "UPDATE memories SET recorded_at=%s, invalid_at=%s, status='deprecated' WHERE id=%s",
            (recorded, changed, memory_id),
        )
        conn.execute(
            "INSERT INTO memory_events (memory_id, scope_id, action, actor, at)"
            " VALUES (%s, %s, 'SUPERSEDE', 'system:test', %s)",
            (memory_id, scope, learned),
        )

    for as_of, expected in ((changed + timedelta(days=1), True), (learned, False)):
        hits = svc.recall(ADMIN, flow, query="Aquamarine launch protocol", as_of=as_of)
        assert (memory_id in {row["id"] for row in hits}) is expected


def test_retention_ignores_already_minimized_confirmations(svc, monkeypatch):
    memory = svc.remember(
        SAGE_FOR_DANA, DEPLOYS_FLOW, content="Blue folder takes priority",
        kind="semantic", origin_kind="explicit_user_ask",
    )
    action = svc.promote(
        SAGE_FOR_DANA, DEPLOYS_FLOW, memory_id=memory["memory_id"],
        target_scope="workspace/T024B",
    )
    assert action["decision"] == "ask"
    svc.confirm_pending(DANA, action["pending_id"], approved=False)
    monkeypatch.setenv("MEMORAMUM_PENDING_ACTION_RETENTION_DAYS", "7")
    monkeypatch.delenv("MEMORAMUM_RAW_EPISODE_RETENTION_DAYS", raising=False)

    retention.run(svc, datetime.now(timezone.utc) + timedelta(days=8))

    with svc.pool.connection() as conn:
        row = conn.execute(
            "SELECT ask_prompt FROM pending_actions WHERE id=%s", (action["pending_id"],),
        ).fetchone()
        assert row["ask_prompt"] == "[resolved]"
        assert conn.execute(
            "SELECT 1 FROM privacy_retention_receipts WHERE object_kind='pending_action'"
            " AND object_id=%s", (action["pending_id"],),
        ).fetchone() is None
