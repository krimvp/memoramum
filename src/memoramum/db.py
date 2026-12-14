"""One transactional Postgres store (ADR-0004)."""

from __future__ import annotations

import importlib.resources
import os
import sys
from functools import cache, partial

import psycopg
from psycopg.conninfo import conninfo_to_dict
from psycopg.rows import dict_row, tuple_row
from psycopg_pool import ConnectionPool, PoolClosed, PoolTimeout, TooManyRequests


def check_organization(conn, org_scope_id: str | None) -> None:
    if org_scope_id is None:
        return
    with conn.cursor(row_factory=tuple_row) as cur:
        bound = cur.execute(
            "SELECT org_scope_id FROM deployment_identity WHERE singleton"
        ).fetchone()
        if bound != (org_scope_id,):
            raise psycopg.OperationalError("database organization mismatch")


def _configure(conn: psycopg.Connection, *, org_scope_id: str | None) -> None:
    check_organization(conn, org_scope_id)
    # Timestamptz values cross both API boundaries as UTC ISO strings, even
    # when the database runs in the operator's local time zone.
    conn.execute("SET TIME ZONE 'UTC'")
    conn.commit()


def make_pool(database_url: str, *, org_scope_id: str | None = None) -> ConnectionPool:
    max_size = int(os.getenv("MEMORAMUM_DB_POOL_SIZE", "10"))
    if not 2 <= max_size <= 200:
        raise ValueError("MEMORAMUM_DB_POOL_SIZE must be in [2, 200]")
    options = conninfo_to_dict(database_url)
    return ConnectionPool(
        database_url,
        min_size=1,
        max_size=max_size,
        timeout=5,
        max_waiting=max_size * 4,
        check=ConnectionPool.check_connection,
        kwargs={
            "row_factory": dict_row,
            "connect_timeout": options.get("connect_timeout", 5),
        },
        configure=partial(_configure, org_scope_id=org_scope_id),
        open=True,
    )


@cache
def migration_files() -> tuple:
    return tuple(
        sorted(
            (
                p
                for p in importlib.resources.files("memoramum.migrations").iterdir()
                if p.name.endswith(".sql")
            ),
            key=lambda p: p.name,
        )
    )


def schema_ready(pool: ConnectionPool) -> bool:
    """Check the deployed schema and runtime role without scanning customer rows."""
    try:
        with pool.connection(timeout=0.5) as conn:
            conn.execute("SET LOCAL statement_timeout = '750ms'")
            row = conn.execute(
                """
                SELECT NOT pg_is_in_recovery()
                   AND current_setting('transaction_read_only') = 'off'
                   AND (SELECT count(*) FROM pg_extension
                        WHERE extname IN ('vector', 'pg_trgm')) = 2
                   AND has_table_privilege('memory_events', 'INSERT')
                   AND has_table_privilege('memories', 'SELECT')
                   AND has_table_privilege('scopes', 'SELECT')
                   AND has_table_privilege('worker_schedule', 'SELECT')
                   AND has_table_privilege('memory_source_scopes', 'SELECT')
                   AND has_table_privilege('extraction_receipts', 'SELECT')
                   AND has_table_privilege('reflection_state', 'SELECT')
                   AND has_table_privilege('reflection_state', 'INSERT')
                   AND has_table_privilege('reflection_state', 'UPDATE')
                   AND has_table_privilege('privacy_retention_receipts', 'INSERT')
                   AND (SELECT count(*) FROM schema_migrations WHERE name = ANY(%s)) = %s
                   AS ready
                """,
                ([f.name for f in migration_files()], len(migration_files())),
            ).fetchone()
            return bool(row and row["ready"])
    except (psycopg.Error, PoolTimeout, PoolClosed, TooManyRequests):
        return False


def migrate(database_url: str, *, org_scope_id: str | None = None) -> list[str]:
    """Serialize competing deploys, including creation of the migration ledger."""
    applied: list[str] = []
    with psycopg.connect(database_url) as conn:
        conn.execute(
            "SELECT pg_advisory_xact_lock(hashtext('memoramum'), hashtext('migrate'))"
        )
        conn.execute(
            "CREATE TABLE IF NOT EXISTS schema_migrations ("
            " name text PRIMARY KEY, applied_at timestamptz NOT NULL DEFAULT now())"
        )
        done = {
            r[0] for r in conn.execute("SELECT name FROM schema_migrations").fetchall()
        }
        for f in migration_files():
            if f.name in done:
                continue
            conn.execute(f.read_text())
            conn.execute("INSERT INTO schema_migrations (name) VALUES (%s)", (f.name,))
            applied.append(f.name)
        if org_scope_id is not None:
            if conn.execute(
                "SELECT 1 FROM scopes WHERE family='org' AND id<>%s LIMIT 1", (org_scope_id,)
            ).fetchone():
                raise psycopg.OperationalError("existing organization mismatch")
            conn.execute(
                "INSERT INTO deployment_identity (org_scope_id) VALUES (%s) ON CONFLICT DO NOTHING",
                (org_scope_id,),
            )
            check_organization(conn, org_scope_id)
    return applied


def main() -> None:
    from .config import settings_from_env

    settings = settings_from_env()
    url = sys.argv[1] if len(sys.argv) > 1 else settings.database_url
    try:
        applied = migrate(url, org_scope_id=settings.production_org)
    except psycopg.Error as error:
        # Never print the DSN or database error details containing row values.
        raise SystemExit(
            f"migration failed ({type(error).__name__}, SQLSTATE {error.sqlstate})"
        ) from None
    print(f"applied: {applied or 'nothing (up to date)'}")
