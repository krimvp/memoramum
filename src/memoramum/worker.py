"""Run scheduled maintenance in a separate process, or as one-shot jobs."""

from __future__ import annotations

import os
import signal
from collections.abc import Callable
from threading import Event

import psycopg

from . import retention
from .config import settings_from_env
from .consolidator import Consolidator
from .db import make_pool, check_organization
from .extraction import ExtractionWorker
from .service import MemoryService
from .telemetry import configure_logging, worker_failure, worker_run, worker_telemetry


def run_job(
    url: str, name: str, run: Callable, *, interval: int = 0, telemetry=None, org_scope_id=None
) -> bool:
    """A session lock covers the job's independent transactions.

    Use a dedicated connection so a session lock can never leak back into
    the pool. Closing on all paths releases the lock, including on failure.
    A one-shot pass ignores the schedule but still respects mutual exclusion.
    """
    with psycopg.connect(url, autocommit=True, connect_timeout=5) as guard:
        check_organization(guard, org_scope_id)
        acquired = guard.execute(
            "SELECT pg_try_advisory_lock(hashtext('memoramum'), hashtext(%s))", (name,)
        ).fetchone()[0]
        if not acquired:
            return False
        if (
            interval
            and guard.execute(
                "SELECT 1 FROM worker_schedule WHERE name=%s"
                " AND last_success_at + make_interval(secs => %s) > now()",
                (name, interval),
            ).fetchone()
        ):
            return False
        with worker_run(name, shared=telemetry):
            run()  # results may contain verbatim episode content; never print them
            guard.execute(
                "INSERT INTO worker_schedule (name, last_success_at) VALUES (%s, now())"
                " ON CONFLICT (name) DO UPDATE SET last_success_at=excluded.last_success_at",
                (name,),
            )
        return True


def _interval(name: str, default: int) -> int:
    text = os.environ.get(name, str(default))
    if not text.isascii() or not text.isdecimal() or not 1 <= int(text) <= 31_536_000:
        raise ValueError(f"{name} must be a positive number of seconds up to one year")
    return int(text)


def run_worker(*, once: str | None = None) -> None:
    configure_logging()
    settings = settings_from_env()
    stop = Event()
    if not once:
        for sig in (signal.SIGINT, signal.SIGTERM):
            signal.signal(sig, lambda *_: stop.set())
    pool = make_pool(settings.database_url, org_scope_id=settings.production_org)
    try:
        service = MemoryService(pool, settings)
        jobs = {"extraction": ExtractionWorker, "consolidator": Consolidator}
        if once:
            if not run_job(settings.database_url, once, jobs[once](service).run, org_scope_id=settings.production_org):
                raise SystemExit("job already running")
            return

        intervals = {
            "extraction": _interval("MEMORAMUM_EXTRACT_INTERVAL_SECONDS", 60),
            "consolidator": _interval("MEMORAMUM_CONSOLIDATE_INTERVAL_SECONDS", 86400),
        }
        passes = {name: job(service).run for name, job in jobs.items()}
        policy = retention.settings_from_env()
        if policy.pending_action_days or policy.raw_episode_days:
            intervals["retention"] = _interval(
                "MEMORAMUM_RETENTION_INTERVAL_SECONDS", 300
            )
            passes["retention"] = lambda: retention.run(service)
        with worker_telemetry() as telemetry:
            while not stop.is_set():
                for name, run in passes.items():
                    if stop.is_set():
                        break
                    try:
                        run_job(
                            settings.database_url,
                            name,
                            run,
                            interval=intervals[name],
                            telemetry=telemetry,
                            org_scope_id=settings.production_org,
                        )
                    except Exception as error:  # noqa: BLE001 - isolate scheduled jobs
                        worker_failure(name, error)
                if telemetry.worker_poll is not None and not stop.is_set():
                    try:
                        with pool.connection() as conn:
                            rows = conn.execute(
                                "SELECT name, last_success_at FROM worker_schedule"
                            )
                            last = {row["name"]: row["last_success_at"] for row in rows}
                        telemetry.record_schedule(last, intervals)
                    except Exception as error:
                        worker_failure("schedule", error)
                stop.wait(min(30, *intervals.values()))
    finally:
        pool.close()


def main(once: str | None = None) -> None:
    try:
        run_worker(once=once)
    except Exception as error:  # noqa: BLE001 - scrub database details at CLI boundary
        raise SystemExit(f"worker stopped ({type(error).__name__})") from None
