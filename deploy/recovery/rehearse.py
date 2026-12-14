#!/usr/bin/env python3
"""Back up, capture completed erasures, and rehearse a sealed PostgreSQL restore."""

from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import os
import subprocess
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic

import psycopg
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict
from psycopg.rows import dict_row

from memoramum import erasure
from memoramum.config import DEFAULT_ATTESTATION_KEY, Settings
from memoramum.db import migration_files
from memoramum.principals import Principal
from memoramum.service import MemoryService


class RecoveryError(Exception):
    pass


def now():
    return datetime.now(UTC).isoformat()


def canonical(payload):
    return json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()


def write_signed(path, payload, key):
    # Exclusive creation keeps an earlier run's evidence intact.
    with path.open("xb") as file:
        file.write(canonical({
            "payload": payload,
            "signature": hmac.digest(key, canonical(payload), "sha256").hex(),
        }))


def read_signed(path, key, kind):
    document = json.loads(path.read_bytes())
    payload = document["payload"]
    expected = hmac.digest(key, canonical(payload), "sha256").hex()
    if not hmac.compare_digest(expected, document["signature"]):
        raise RecoveryError("artifact authentication failed")
    if payload["version"] != 1 or payload["kind"] != kind:
        raise RecoveryError("unexpected recovery artifact type or version")
    return payload


def digest(path):
    with path.open("rb") as file:
        return hashlib.file_digest(file, "sha256").hexdigest()


def postgres_tool(*args, dsn):
    # Keep connection credentials out of argv and database diagnostics out of logs.
    parameters = conninfo_to_dict(dsn)
    if any("\n" in value or "\r" in value for value in parameters.values()):
        raise RecoveryError("connection parameters cannot contain line breaks")
    with TemporaryDirectory() as temporary:
        config = Path(temporary) / "pg_service.conf"
        config.write_text("[recovery_tool]\n" + "".join(
            f"{name}={value}\n" for name, value in parameters.items()
        ))
        result = subprocess.run(
            (*args, "--dbname=service=recovery_tool"),
            env={**os.environ, "PGSERVICEFILE": str(config)},
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            check=False,
        )
    if result.returncode:
        raise RecoveryError(f"{args[0]} failed (exit {result.returncode})")


def snapshot(conn):
    conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")


def inventory(conn):
    return {
        table: conn.execute(
            sql.SQL("SELECT count(*) AS n FROM public.{}").format(sql.Identifier(table))
        ).fetchone()["n"]
        for table in ("scopes", "memories", "episodes", "memory_events", "erasure_requests")
    }


def erasures(conn, attestation_key):
    rows = conn.execute(
        "SELECT id::text, subject, legal_basis, completed_at, attestation"
        " FROM public.erasure_requests ORDER BY completed_at, id"
    ).fetchall()
    for row in rows:
        signed = row["attestation"]
        if (row["completed_at"] is None or not isinstance(signed, dict)
                or signed.get("verified") is not True
                or signed.get("request_id") != row["id"]
                or signed.get("subject") != row["subject"]
                or signed.get("legal_basis") != row["legal_basis"]
                or not erasure.verify_attestation(signed, attestation_key)):
            raise RecoveryError("source erasure is incomplete or its attestation failed verification")
    return rows


def check_schema(conn):
    applied = conn.execute("SELECT name FROM public.schema_migrations ORDER BY name").fetchall()
    if [row["name"] for row in applied] != [file.name for file in migration_files()]:
        raise RecoveryError("database migrations do not match this build")


def backup(directory, dsn, key, attestation_key):
    directory.mkdir(mode=0o700)
    dump = directory / "database.dump"
    with psycopg.connect(dsn, row_factory=dict_row) as conn:
        snapshot(conn)
        point = conn.execute("SELECT pg_export_snapshot() AS token, now() AS at").fetchone()
        check_schema(conn)
        baseline = erasures(conn, attestation_key)
        counts = inventory(conn)
        postgres_tool("pg_dump", "--format=custom", "--no-owner", "--no-acl",
                      "--snapshot", point["token"], "--file", str(dump), dsn=dsn)
    write_signed(directory / "manifest.json", {
        "kind": "snapshot", "version": 1, "dump_sha256": digest(dump),
        "snapshot_at": point["at"].isoformat(), "counts": counts,
        "baseline": {row["id"]: row["attestation"]["signature"] for row in baseline},
    }, key)
    return {"snapshot_at": point["at"].isoformat(), "dump_sha256": digest(dump)}


def export_erasures(directory, path, dsn, key, attestation_key):
    manifest = read_signed(directory / "manifest.json", key, "snapshot")
    with psycopg.connect(dsn, row_factory=dict_row) as conn:
        snapshot(conn)
        point = conn.execute("SELECT now() AS at").fetchone()["at"]
        check_schema(conn)
        rows = erasures(conn, attestation_key)
    current = {row["id"]: row["attestation"]["signature"] for row in rows}
    if any(current.get(request) != signature for request, signature in manifest["baseline"].items()):
        raise RecoveryError("erasure history does not contain the backup baseline")
    delta = [row["attestation"] for row in rows if row["id"] not in manifest["baseline"]]
    write_signed(path, {
        "kind": "erasure export", "version": 1, "captured_at": point.isoformat(),
        "dump_sha256": manifest["dump_sha256"], "erasures": delta,
    }, key)
    return {"captured_at": point.isoformat(), "erasure_count": len(delta)}


def require_sealed(conn):
    database = conn.info.dbname
    if not database.endswith("_recovery"):
        raise RecoveryError("restore requires a database ending in _recovery")
    row = conn.execute(
        "SELECT pg_get_userbyid(datdba) = current_user AS owner,"
        " EXISTS (SELECT FROM pg_stat_activity WHERE datname=current_database()"
        " AND backend_type='client backend' AND pid<>pg_backend_pid()) AS clients,"
        " EXISTS (SELECT FROM pg_roles WHERE rolcanlogin AND NOT rolsuper"
        " AND rolname<>current_user AND has_database_privilege(oid, d.oid, 'CONNECT')) AS accessible"
        " FROM pg_database d WHERE datname=current_database()"
    ).fetchone()
    if not row["owner"] or row["clients"] or row["accessible"]:
        raise RecoveryError("restore database must be sealed to its owner")


def require_empty(conn):
    row = conn.execute(
        "SELECT EXISTS (SELECT FROM pg_namespace"
        " WHERE nspname NOT IN ('information_schema', 'public') AND nspname !~ '^pg_')"
        " OR EXISTS (SELECT FROM pg_class WHERE relnamespace='public'::regnamespace)"
        " OR EXISTS (SELECT FROM pg_extension WHERE extname <> 'plpgsql') AS occupied"
    ).fetchone()
    if row["occupied"]:
        raise RecoveryError("restore database must be empty")


def restore(directory, journal_path, dsn, key, settings):
    started = monotonic()
    manifest = read_signed(directory / "manifest.json", key, "snapshot")
    journal = read_signed(journal_path, key, "erasure export")
    dump = directory / "database.dump"
    if manifest["dump_sha256"] != journal["dump_sha256"] or digest(dump) != manifest["dump_sha256"]:
        raise RecoveryError("snapshot digest mismatch")
    if datetime.fromisoformat(journal["captured_at"]) < datetime.fromisoformat(manifest["snapshot_at"]):
        raise RecoveryError("erasure export precedes the snapshot")
    seen = set(manifest["baseline"])
    for attestation in journal["erasures"]:
        request = attestation["request_id"]
        if (request in seen or attestation["verified"] is not True
                or not erasure.verify_attestation(attestation, settings.attestation_key)):
            raise RecoveryError("journal erasure attestation failed verification")
        seen.add(request)

    with psycopg.connect(dsn, row_factory=dict_row) as conn:
        secured = conn.execute(
            "SELECT pg_try_advisory_lock(hashtext('memoramum/recovery')) AS locked"
        ).fetchone()
        if not secured["locked"]:
            raise RecoveryError("a recovery rehearsal is already using this database")
        require_sealed(conn)
        require_empty(conn)
        conn.commit()
        postgres_tool("pg_restore", "--single-transaction", "--exit-on-error", "--no-owner",
                      "--no-acl", str(dump), dsn=dsn)

        require_sealed(conn)
        check_schema(conn)
        if inventory(conn) != manifest["counts"]:
            raise RecoveryError("restored table counts do not match the snapshot")
        baseline = erasures(conn, settings.attestation_key)
        if {row["id"]: row["attestation"]["signature"] for row in baseline} != manifest["baseline"]:
            raise RecoveryError("restored erasure history does not match the snapshot")
        svc = MemoryService(None, settings)
        verified = []
        for original in journal["erasures"]:
            result = erasure.run(
                svc, conn.cursor(), principal=Principal("system:recovery"),
                subject=original["subject"], legal_basis=original["legal_basis"], note="",
            )
            attestation = result["attestation"]
            if not attestation["verified"] or not erasure.verify_attestation(
                attestation, settings.attestation_key
            ):
                raise RecoveryError("replayed erasure failed verification")
            verified.append(attestation["signature"])
        require_sealed(conn)
    return {
        "snapshot_at": manifest["snapshot_at"], "erasure_export_at": journal["captured_at"],
        "snapshot_counts": manifest["counts"], "dump_sha256": manifest["dump_sha256"],
        "verified_replay_signatures": verified, "database_sealed": True,
        "elapsed_seconds": round(monotonic() - started, 3), "completed_at": now(),
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    for command in ("backup", "export-erasures", "restore"):
        sub = commands.add_parser(command)
        sub.add_argument("backup_dir", type=Path)
        if command != "backup":
            sub.add_argument("erasure_export", type=Path)
    args = parser.parse_args()
    os.umask(0o077)
    try:
        key = os.environ["MEMORAMUM_RECOVERY_KEY"].encode()
        settings = Settings()
        attestation_key = settings.attestation_key
        if (len(key) < 32 or key == attestation_key.encode()
                or attestation_key == DEFAULT_ATTESTATION_KEY or not attestation_key):
            raise RecoveryError("recovery requires two distinct deployment secrets")
        if args.command == "restore":
            result = restore(args.backup_dir, args.erasure_export,
                             os.environ["MEMORAMUM_RECOVERY_TARGET_DSN"], key, settings)
        else:
            dsn = os.environ["MEMORAMUM_RECOVERY_SOURCE_DSN"]
            if args.command == "backup":
                result = backup(args.backup_dir, dsn, key, attestation_key)
            else:
                result = export_erasures(args.backup_dir, args.erasure_export, dsn, key, attestation_key)
    except RecoveryError as error:
        parser.exit(1, f"recovery failed: {error}\n")
    except (OSError, ValueError, TypeError, KeyError, psycopg.Error) as error:
        parser.exit(1, f"recovery failed ({type(error).__name__})\n")
    print(json.dumps(result, sort_keys=True))


if __name__ == "__main__":
    main()
