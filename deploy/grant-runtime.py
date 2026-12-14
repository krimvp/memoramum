"""Apply the local runtime role's grants after successful schema migration."""
import psycopg

from memoramum.config import settings_from_env

url = settings_from_env().database_url
with psycopg.connect(url) as conn:
    conn.execute(
        """
        GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO memoramum_app;
        GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO memoramum_app;
        REVOKE UPDATE, DELETE ON memory_events FROM memoramum_app;
        REVOKE UPDATE, DELETE ON privacy_retention_receipts FROM memoramum_app;
        REVOKE INSERT, UPDATE, DELETE ON schema_migrations, deployment_identity FROM memoramum_app;
        """
    )
