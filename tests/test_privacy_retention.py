from datetime import datetime, timezone

import pytest

from conftest import DANA
from memoramum import retention


def test_disabled_retention_does_not_open_database(monkeypatch):
    monkeypatch.delenv("MEMORAMUM_RAW_EPISODE_RETENTION_DAYS", raising=False)
    monkeypatch.delenv("MEMORAMUM_PENDING_ACTION_RETENTION_DAYS", raising=False)
    assert retention.run(None) == {
        "episodes_scrubbed": 0, "pending_actions_expired": 0, "resolved_copies_scrubbed": 0,
    }


def test_retention_minimizes_content_and_keeps_receipts(svc, monkeypatch):
    monkeypatch.setenv("MEMORAMUM_RAW_EPISODE_RETENTION_DAYS", "7")
    monkeypatch.setenv("MEMORAMUM_PENDING_ACTION_RETENTION_DAYS", "7")
    monkeypatch.setenv("MEMORAMUM_PRIVACY_RETENTION_BATCH_SIZE", "1")
    now = datetime(2000, 1, 15, tzinfo=timezone.utc)
    with svc.pool.connection() as conn:
        old_episode, fresh_episode = [
            conn.execute(
                "INSERT INTO episodes (scope_id, source_kind, external_ref, content,"
                " occurred_at, recorded_at) VALUES ('channel/C0DEP', 'api_call',"
                " '{\"source\":\"ref\"}', 'verbatim', '1999-12-01', %s) RETURNING id",
                (date,),
            ).fetchone()["id"]
            for date in ("2000-01-08", "2000-01-09")
        ]
        expired, resolved = [
            conn.execute(
                "INSERT INTO pending_actions (action, payload, requested_by, target_scope_id,"
                " confirmer, ask_prompt, note, created_at, resolved_at, approved, resolved_by)"
                " VALUES ('remember', '{\"content\":\"candidate\"}', 'agent:sage',"
                " 'channel/C0DEP', 'flow_user', 'a prompt', 'a note', %s, %s, %s, %s)"
                " RETURNING id",
                (created, resolved_at, approval, resolved_by),
            ).fetchone()["id"]
            for created, resolved_at, approval, resolved_by in (
                ("2000-01-07", None, None, None),
                ("2000-01-08", "2000-01-09", True, "user:dana"),
            )
        ]
    first = retention.run(svc, now)
    assert (first["episodes_scrubbed"], first["pending_actions_expired"],
            first["resolved_copies_scrubbed"]) == (1, 1, 0)
    second = retention.run(svc, now)
    assert (second["episodes_scrubbed"], second["pending_actions_expired"],
            second["resolved_copies_scrubbed"]) == (0, 0, 1)
    assert retention.run(svc, now)["resolved_copies_scrubbed"] == 0
    with pytest.raises(ValueError, match="already resolved"):
        svc.confirm_pending(DANA, str(expired), approved=True)
    with svc.pool.connection() as conn:
        ep = conn.execute("SELECT * FROM episodes WHERE id=%s", (old_episode,)).fetchone()
        assert ep["content"] is None and ep["external_ref"] == {"source": "ref"}
        assert conn.execute(
            "SELECT content FROM episodes WHERE id=%s", (fresh_episode,),
        ).fetchone()["content"] == "verbatim"
        row = conn.execute("SELECT * FROM pending_actions WHERE id=%s", (resolved,)).fetchone()
        assert row["approved"] is True and row["resolved_by"] == "user:dana"
        assert not row["payload"] and row["note"] is None and row["ask_prompt"] == "[expired]"
        receipts = conn.execute(
            "SELECT * FROM privacy_retention_receipts WHERE run_id IN (%s, %s)",
            (first["run_id"], second["run_id"]),
        ).fetchall()
        assert {r["object_id"]: r["disposition"] for r in receipts} == {
            old_episode: "excerpt_removed", expired: "expired", resolved: "copy_removed",
        }
        assert all(r["actor"] == "system:retention" and r["policy_days"] == 7 for r in receipts)
