"""Apply package migrations and grant bounded runtime privileges."""

import os
from pathlib import Path

import psycopg
from psycopg import sql

from memoramum.db import migrate


def main():
    url = Path(os.environ["MEMORAMUM_DATABASE_URL_FILE"]).read_text().strip()
    runtime_role = os.environ["MEMORAMUM_RUNTIME_ROLE"]
    role = sql.Identifier(runtime_role)
    try:
        with psycopg.connect(url) as conn:
            current_user = conn.execute("SELECT current_user").fetchone()[0]
            if current_user == runtime_role:
                raise SystemExit("migration requires a schema owner distinct from the runtime role")
        applied = migrate(url, org_scope_id=os.environ["MEMORAMUM_ORG_SCOPE"])
        with psycopg.connect(url) as conn:
            for statement in (
                "GRANT USAGE ON SCHEMA public TO {}",
                "GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO {}",
                "GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO {}",
                "REVOKE UPDATE, DELETE ON TABLE public.memory_events FROM {}",
                "REVOKE UPDATE, DELETE ON TABLE public.privacy_retention_receipts FROM {}",
                "REVOKE INSERT, UPDATE, DELETE ON TABLE public.schema_migrations, public.deployment_identity FROM {}",
            ):
                conn.execute(sql.SQL(statement).format(role))
    except psycopg.Error as error:
        raise SystemExit(
            f"migration or grants failed ({type(error).__name__}, SQLSTATE {error.sqlstate})"
        ) from None
    print(f"applied: {applied or 'nothing (up to date)'}; runtime grants updated")


if __name__ == "__main__":
    main()
