"""Operational contracts tested with a real Postgres and both ASGI facades."""

import asyncio
import threading
from concurrent.futures import ThreadPoolExecutor

import psycopg
import pytest
from conftest import TEST_DB
from fastapi.testclient import TestClient

from memoramum.config import Settings
from memoramum.db import make_pool, migrate, migration_files, schema_ready
from memoramum.mcp_server import create_mcp_app
from memoramum.rest import create_app
from memoramum.worker import run_job


def test_connections_normalize_timestamps(pool):
    with pool.connection() as conn:
        assert conn.execute("SHOW TIME ZONE").fetchone()["TimeZone"] == "UTC"


def test_readiness_checks_all_migrations_and_recovers(pool):
    assert schema_ready(pool)
    with pool.connection() as conn:
        conn.execute(
            "DELETE FROM schema_migrations WHERE name=%s", (migration_files()[0].name,)
        )
    try:
        assert not schema_ready(pool)
    finally:
        with pool.connection() as conn:
            conn.execute(
                "INSERT INTO schema_migrations (name) VALUES (%s)",
                (migration_files()[0].name,),
            )
    assert schema_ready(pool)


def test_parallel_migrators_serialize_before_the_ledger(pool):
    # Simulate the point immediately before the operational scheduling migration.
    latest = "0009_worker_schedule.sql"
    with pool.connection() as conn:
        conn.execute("DROP TABLE worker_schedule")
        conn.execute("DELETE FROM schema_migrations WHERE name=%s", (latest,))
    with ThreadPoolExecutor(max_workers=4) as executor:
        results = list(executor.map(migrate, [TEST_DB] * 4))
    assert sorted(results) == [[], [], [], [latest]]
    assert schema_ready(pool)


@pytest.mark.parametrize("factory", [create_app, create_mcp_app])
def test_probe_lifetimes_and_correlation(factory, svc, monkeypatch):
    settings = Settings(database_url=TEST_DB, api_tokens=(("agent:sage", "token"),))
    with TestClient(factory(service=svc, settings=settings)) as client:
        for path in ("/livez", "/readyz"):
            response = client.get(path)
            assert response.status_code == 200 and response.json() == {"ok": True}
            assert response.headers["cache-control"] == "no-store"
            assert len(response.headers["x-request-id"]) == 32
        failed = client.get("/v1/metrics" if factory is create_app else "/mcp")
        assert failed.status_code == 401 and "x-request-id" in failed.headers

        def unavailable(*args, **kwargs):
            raise psycopg.OperationalError("sensitive connection details")

        monkeypatch.setattr(svc.pool, "connection", unavailable)
        assert client.get("/livez").status_code == 200
        response = client.get("/readyz")
        assert response.status_code == 503 and response.json() == {"ok": False}
    assert not svc.pool.closed


@pytest.mark.parametrize("factory", [create_app, create_mcp_app])
def test_shutdown_closes_owned_pool(factory, pool, monkeypatch):
    owned = make_pool(TEST_DB)
    monkeypatch.setattr(f"{factory.__module__}.make_pool", lambda _url, **_kw: owned)
    with TestClient(factory(settings=Settings(database_url=TEST_DB))) as client:
        assert client.get("/readyz").status_code == 200
    assert owned.closed
    assert not schema_ready(owned)


def test_schedule_survives_restart_and_a_failed_run_is_still_due(pool):
    calls = []

    def fail():
        raise RuntimeError("try again")

    with pytest.raises(RuntimeError):
        run_job(TEST_DB, "retry", fail, interval=3600)
    assert run_job(TEST_DB, "retry", lambda: calls.append(1), interval=3600)
    assert not run_job(TEST_DB, "retry", lambda: calls.append(2), interval=3600)
    assert run_job(TEST_DB, "retry", lambda: calls.append(3))
    assert calls == [1, 3]


def test_simultaneous_workers_exclude_same_job(pool):
    started = threading.Event()
    release = threading.Event()

    def hold():
        started.set()
        assert release.wait(5)

    with ThreadPoolExecutor(max_workers=1) as executor:
        future = executor.submit(run_job, TEST_DB, "busy", hold)
        try:
            assert started.wait(5)
            assert not run_job(TEST_DB, "busy", lambda: pytest.fail("duplicate"))
            assert run_job(TEST_DB, "other", lambda: None)
        finally:
            release.set()
        assert future.result()


async def test_mcp_sync_work_runs_off_event_loop(svc, monkeypatch):
    from conftest import DEPLOYS_FLOW, SAGE_FOR_DANA

    from memoramum.mcp_server import build_server

    server = build_server(svc, SAGE_FOR_DANA, DEPLOYS_FLOW)
    loop_thread = threading.get_ident()
    calls = []

    def recall(*args, **kwargs):
        calls.append(threading.get_ident())
        return []

    monkeypatch.setattr(svc, "recall", recall)
    await asyncio.wait_for(
        server.call_tool("memory_recall", {"query": "test"}), timeout=5
    )
    assert len(calls) == 1 and calls[0] != loop_thread
