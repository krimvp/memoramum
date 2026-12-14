"""Rehearse loss of a writable primary with two disposable PostgreSQL nodes."""

import argparse
import json
import os
import secrets
import socket
import subprocess
import sys
import time
from pathlib import Path
from tempfile import TemporaryDirectory

import psycopg
from psycopg.conninfo import make_conninfo

from memoramum.db import make_pool, migrate, schema_ready
from memoramum.worker import run_job


def wait_for(predicate, description, timeout=30):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if predicate():
            return
        time.sleep(0.1)
    raise RuntimeError(f"timeout waiting for {description}")


def rehearse(root, *, include_recovery=False):
    # Never accept a caller-supplied target. The two disposable nodes use
    # ephemeral loopback ports and credentials held in a private directory.
    env = {k: v for k, v in os.environ.items() if not k.startswith("PG")}
    primary, standby = root / "primary", root / "standby"
    host = "127.0.0.1"
    with socket.socket() as a, socket.socket() as b:
        for sock in (a, b):
            sock.bind((host, 0))
        ports = tuple(str(sock.getsockname()[1]) for sock in (a, b))
    pwfile, passfile = root / "initial", root / "passfile"
    secret = secrets.token_urlsafe(36)
    pwfile.write_text(secret + "\n")
    passfile.write_text(f"{host}:*:*:drill:{secret}\n")
    passfile.chmod(0o600)
    login = dict(
        user="drill", dbname="postgres", connect_timeout=3, passfile=str(passfile)
    )

    def cli(*args):
        subprocess.run(args, env=env, check=True, stdout=subprocess.DEVNULL, timeout=45)

    def start(node, port):
        cli(
            "pg_ctl",
            "-D",
            node,
            "-l",
            root / (node.name + ".log"),
            "-o",
            f"-k '' -p {port} -h {host} -c wal_level=replica -c wal_keep_size=64MB",
            "-w",
            "start",
        )

    def stop(node):
        if (node / "postmaster.pid").exists():
            cli("pg_ctl", "-D", node, "-w", "-m", "fast", "stop")

    def url(port):
        return make_conninfo(host=host, port=port, **login)

    try:
        cli(
            "initdb",
            "-D",
            primary,
            "--auth-local=reject",
            "--auth-host=scram-sha-256",
            "--username=drill",
            f"--pwfile={pwfile}",
            "--encoding=UTF8",
            "--locale=C",
        )
        start(primary, ports[0])
        migrate(url(ports[0]), org_scope_id="org:drill")
        cli(
            "pg_basebackup",
            "-D",
            standby,
            "-d",
            url(ports[0]),
            "-R",
            "-X",
            "stream",
            "-c",
            "fast",
        )
        start(standby, ports[1])
        cluster = make_conninfo(
            host=f"{host},{host}",
            port=",".join(ports),
            target_session_attrs="read-write",
            **login,
        )
        with make_pool(cluster, org_scope_id="org:drill") as pool:
            if not schema_ready(pool):
                raise RuntimeError("initial primary not ready")
            # Write after the base backup. Observing this on standby proves
            # WAL replay has caught up for the exact checkpoint under test.
            run_job(cluster, "failover-drill", lambda: None, org_scope_id="org:drill")
            with psycopg.connect(url(ports[1]), autocommit=True) as replica:

                def replicated():
                    return replica.execute(
                        "SELECT pg_is_in_recovery() AND EXISTS"
                        " (SELECT FROM worker_schedule WHERE name='failover-drill')"
                    ).fetchone()[0]

                wait_for(replicated, "standby replay")
            started = time.monotonic()
            stop(primary)
            if schema_ready(pool):
                raise RuntimeError("read-only replica passed readiness")
            cli("pg_ctl", "-D", standby, "-w", "promote")
            wait_for(lambda: schema_ready(pool), "existing pool to reconnect")
            with pool.connection() as conn:
                row = conn.execute(
                    "SELECT current_setting('port') AS port, NOT pg_is_in_recovery() AS writable"
                ).fetchone()
                if not row["writable"] or row["port"] != ports[1]:
                    raise RuntimeError("failed to reach promoted writer")
                conn.execute(
                    "INSERT INTO scopes (id, family) VALUES ('org:drill', 'org')"
                )
            if run_job(
                cluster, "failover-drill", lambda: None, interval=3600, org_scope_id="org:drill"
            ):
                raise RuntimeError("successful job replayed after failover")
            elapsed = time.monotonic() - started
            if include_recovery:
                with psycopg.connect(url(ports[1]), autocommit=True) as conn:
                    conn.execute("CREATE DATABASE rehearsal_test")
                admin = make_conninfo(url(ports[1]), dbname="rehearsal_test")
                child_env = {
                    key: val
                    for key, val in env.items()
                    if not key.startswith(("MEMORAMUM_", "OTEL_"))
                }
                child_env["MEMORAMUM_RECOVERY_TEST_DSN"] = admin
                test = (
                    Path(__file__).resolve().parents[2]
                    / "tests/test_recovery_rehearsal.py"
                )
                subprocess.run(
                    [sys.executable, "-m", "pytest", "-q", test],
                    env=child_env,
                    check=True,
                    timeout=120,
                )
            return dict(
                recovery_test=include_recovery,
                replayed=True,
                rejected_read_only=True,
                reconnected=True,
                schedule_preserved=True,
                seconds=round(elapsed, 3),
            )
    except Exception:
        for logfile in root.glob("*.log"):
            print(logfile.read_text()[-1500:])
        raise
    finally:
        stop(standby)
        stop(primary)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--include-recovery", action="store_true")
    args = parser.parse_args()
    with TemporaryDirectory(prefix="memor-ha-", dir="/tmp") as work:
        print(json.dumps(rehearse(Path(work), include_recovery=args.include_recovery)))
