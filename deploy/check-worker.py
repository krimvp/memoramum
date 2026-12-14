"""Check the first scheduled pass from inside the local worker container."""

import time

import psycopg

from memoramum.config import settings_from_env

with psycopg.connect(
    settings_from_env().database_url, autocommit=True, connect_timeout=5
) as conn:
    for _ in range(30):
        jobs = {name for (name,) in conn.execute("SELECT name FROM worker_schedule")}
        if {"extraction", "consolidator"} <= jobs:
            print("Both scheduled jobs have completed a pass.")
            break
        time.sleep(1)
    else:
        raise SystemExit("Missing successful extraction or consolidation pass")
