"""Check successful scheduled passes from inside the local worker container."""

import time

import psycopg

from memoramum.config import settings_from_env
from memoramum.db import check_organization
from memoramum.worker import scheduled_intervals

settings = settings_from_env()
intervals = scheduled_intervals()
poll_grace = min(30, *intervals.values())
with psycopg.connect(
    settings.database_url, autocommit=True, connect_timeout=5
) as conn:
    conn.execute("SET statement_timeout = '5s'")
    check_organization(conn, settings.production_org)
    for _ in range(31):
        ages = dict(conn.execute(
            "SELECT name, extract(epoch FROM now() - last_success_at)"
            " FROM worker_schedule"
        ).fetchall())
        overdue = [
            job for job, interval in intervals.items()
            if job not in ages or ages[job] > interval + poll_grace
        ]
        if not overdue:
            print("All enabled scheduled jobs have completed a recent pass.")
            break
        time.sleep(1)
    else:
        raise SystemExit("Missing or overdue successful worker passes: " + ", ".join(overdue))
