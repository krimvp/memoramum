"""Production installation boundaries against real PostgreSQL."""
import psycopg
import pytest

from conftest import SYSTEM, TEST_DB
from memoramum.config import Settings
from memoramum.db import check_organization, make_pool, migrate, schema_ready
from memoramum.service import AccessDenied, MemoryService
from memoramum.worker import run_job


def test_database_organization_checked_before_serving_and_scheduling(svc, pool):
    with pool.connection() as conn, pytest.raises(psycopg.OperationalError, match="mismatch"):
        check_organization(conn, "org:acme")
    with pytest.raises(psycopg.OperationalError, match="existing organization"):
        migrate(TEST_DB, org_scope_id="org:wrong")
    migrate(TEST_DB, org_scope_id="org:acme")
    try:
        assert migrate(TEST_DB, org_scope_id="org:acme") == []
        with make_pool(TEST_DB, org_scope_id="org:acme") as bound:
            assert schema_ready(bound)
        with pool.connection() as conn, pytest.raises(psycopg.OperationalError, match="mismatch"):
            check_organization(conn, "org:wrong")
        with pytest.raises(psycopg.OperationalError, match="mismatch"):
            run_job(TEST_DB, "isolation", lambda: pytest.fail("job ran"), org_scope_id="org:wrong")
    finally:
        with pool.connection() as conn:
            conn.execute("DELETE FROM deployment_identity")


def test_production_organization_and_excerpt_policy(svc, pool):
    settings = Settings(database_url=TEST_DB, environment="production", attestation_key="a" * 48)
    hosted = MemoryService(pool, settings)
    with pytest.raises(AccessDenied):
        hosted.create_scope(SYSTEM, scope_id="org:other", family="org")
    for content, expected in (("BSN: 123.456.782", None), ("release completed", "release completed")):
        row = hosted.register_episode(
            SYSTEM, scope_id="channel/C0DEP", source_kind="slack_message",
            external_ref={}, content=content,
        )
        assert row["content"] == expected
