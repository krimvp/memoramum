from contextlib import contextmanager
from types import SimpleNamespace

import pytest

from conftest import TEST_DB
from memoramum import worker


def test_shutdown_after_guard_preflight_skips_pass(pool):
    name = "shutdown_during_preflight"
    assert not worker.run_job(
        TEST_DB, name, lambda: pytest.fail("pass started during shutdown"),
        stopping=lambda: True,
    )
    with pool.connection() as conn:
        assert conn.execute(
            "SELECT name FROM worker_schedule WHERE name=%s", (name,)
        ).fetchone() is None
    assert worker.run_job(TEST_DB, name, lambda: None)


def test_failed_overdue_pass_preserves_last_success(pool):
    name = "previous_success"
    with pool.connection() as conn:
        before = conn.execute(
            "INSERT INTO worker_schedule (name, last_success_at)"
            " VALUES (%s, now() - interval '1 day') RETURNING last_success_at",
            (name,),
        ).fetchone()["last_success_at"]

    def fail():
        raise RuntimeError("pass failed")

    with pytest.raises(RuntimeError):
        worker.run_job(TEST_DB, name, fail, interval=60)
    with pool.connection() as conn:
        assert conn.execute(
            "SELECT last_success_at FROM worker_schedule WHERE name=%s", (name,)
        ).fetchone()["last_success_at"] == before
    assert worker.run_job(TEST_DB, name, lambda: None, interval=60)
    assert not worker.run_job(TEST_DB, name, lambda: pytest.fail("ran early"), interval=60)


def test_shutdown_finishes_active_pass_and_restores_handlers(pool, monkeypatch):
    from signal import SIGTERM, getsignal, raise_signal

    order = []
    owned = worker.make_pool(TEST_DB)
    previous = getsignal(SIGTERM)
    monkeypatch.setattr(worker, "configure_logging", lambda: None)
    monkeypatch.setattr(worker, "settings_from_env", lambda: SimpleNamespace(
        database_url=TEST_DB, production_org=None,
    ))
    monkeypatch.setattr(worker, "make_pool", lambda *args, **kwargs: owned)
    monkeypatch.setattr(worker, "MemoryService", lambda *args: object())
    monkeypatch.setattr(worker, "scheduled_intervals", lambda: {
        "extraction": 60, "consolidator": 86400,
    })

    def run():
        assert order == ["poll"]
        raise_signal(SIGTERM)
        order.append("completed")

    monkeypatch.setattr(worker, "ExtractionWorker", lambda svc: SimpleNamespace(run=run))
    monkeypatch.setattr(worker, "Consolidator", lambda svc: SimpleNamespace(
        run=lambda: pytest.fail("new pass started during shutdown"),
    ))

    @contextmanager
    def telemetry():
        yield SimpleNamespace(
            worker_poll=object(), record_schedule=lambda *_: order.append("poll"),
            span=lambda _: _empty_span(), run_count=None,
        )

    @contextmanager
    def _empty_span():
        yield

    monkeypatch.setattr(worker, "worker_telemetry", telemetry)
    with pool.connection() as conn:
        conn.execute("DELETE FROM worker_schedule WHERE name IN ('extraction', 'consolidator')")
    worker.run_worker()
    assert order == ["poll", "completed"]
    assert owned.closed
    assert getsignal(SIGTERM) == previous
    with pool.connection() as conn:
        assert conn.execute(
            "SELECT name FROM worker_schedule WHERE name='extraction'"
        ).fetchone() == {"name": "extraction"}


def test_smoke_check_requires_recent_success_from_enabled_jobs(pool, monkeypatch, capsys):
    import runpy
    from pathlib import Path

    script = Path(__file__).resolve().parents[1] / "deploy" / "check-worker.py"
    monkeypatch.setattr("memoramum.config.settings_from_env", lambda: SimpleNamespace(
        database_url=TEST_DB, production_org=None,
    ))
    monkeypatch.setenv("MEMORAMUM_EXTRACT_INTERVAL_SECONDS", "60")
    monkeypatch.setenv("MEMORAMUM_PENDING_ACTION_RETENTION_DAYS", "1")
    monkeypatch.setattr("time.sleep", lambda _: None)

    names = ("extraction", "consolidator", "retention")
    with pool.connection() as conn:
        conn.execute("DELETE FROM worker_schedule WHERE name=ANY(%s)", (list(names),))
        conn.execute(
            "INSERT INTO worker_schedule VALUES"
            " ('extraction', now() - interval '1 day'), ('consolidator', now())"
        )
    try:
        with pytest.raises(SystemExit, match="extraction, retention"):
            runpy.run_path(str(script))
        with pool.connection() as conn:
            conn.execute("UPDATE worker_schedule SET last_success_at=now() WHERE name='extraction'")
            conn.execute("INSERT INTO worker_schedule VALUES ('retention', now())")
        runpy.run_path(str(script))
        assert "All enabled scheduled jobs" in capsys.readouterr().out
    finally:
        with pool.connection() as conn:
            conn.execute("DELETE FROM worker_schedule WHERE name=ANY(%s)", (list(names),))
