"""Opt-in native PostgreSQL backup and restore, including a corrupted dump."""

import importlib.util
import os
import shutil
from pathlib import Path
from uuid import uuid4

import psycopg
import pytest
from psycopg import sql
from psycopg.conninfo import make_conninfo
from psycopg.rows import dict_row

from memoramum import erasure
from memoramum.config import Settings
from memoramum.db import migrate
from memoramum.principals import Principal
from memoramum.service import MemoryService

SCRIPT = Path(__file__).resolve().parents[1] / "deploy/recovery/rehearse.py"
SPEC = importlib.util.spec_from_file_location("rehearse", SCRIPT)
recovery = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(recovery)


def test_native_recovery_replays_erasures_and_refuses_corruption(tmp_path):
    admin_dsn = os.getenv("MEMORAMUM_RECOVERY_TEST_DSN")
    if not admin_dsn or not all(shutil.which(tool) for tool in ("pg_dump", "pg_restore")):
        pytest.skip("set MEMORAMUM_RECOVERY_TEST_DSN and install native PostgreSQL tools")
    prefix = f"rehearsal_{uuid4().hex}"
    source = make_conninfo(admin_dsn, dbname=f"{prefix}_test")
    target = make_conninfo(admin_dsn, dbname=f"{prefix}_recovery")
    source_name = sql.Identifier(f"{prefix}_test")
    target_name = sql.Identifier(f"{prefix}_recovery")
    key = b"fixture-recovery-secret-32-characters"
    settings = Settings(attestation_key="fixture-attestation-secret")
    bundle = tmp_path / "backup"
    journal = tmp_path / "journal.json"
    with psycopg.connect(admin_dsn, autocommit=True) as admin:
        assert admin.info.dbname.endswith("_test")
        admin.execute(sql.SQL("CREATE DATABASE {} TEMPLATE template0").format(source_name))
        try:
            admin.execute(sql.SQL("CREATE DATABASE {} TEMPLATE template0").format(target_name))
            admin.execute(sql.SQL("REVOKE CONNECT ON DATABASE {} FROM PUBLIC").format(target_name))
            migrate(source)
            with psycopg.connect(source, row_factory=dict_row) as conn:
                conn.execute("INSERT INTO scopes (id, family) VALUES ('org:acme', 'org')")
                conn.execute(
                    "INSERT INTO memories (kind, content, scope_id, subject_ids)"
                    " VALUES ('semantic', 'erase this', 'org:acme', '{user:dana}'),"
                    " ('semantic', 'survives', 'org:acme', '{user:li}')"
                )
                conn.execute(
                    "INSERT INTO episodes (scope_id, source_kind, external_ref, content, author, occurred_at)"
                    " VALUES ('org:acme', 'api_call', '{}', 'erase excerpt', 'user:dana', now())"
                )
            recovery.backup(bundle, source, key, settings.attestation_key)
            with psycopg.connect(source, row_factory=dict_row) as conn:
                erasure.run(MemoryService(None, settings), conn.cursor(),
                            principal=Principal("user:dana"), subject="user:dana",
                            legal_basis="gdpr_art_17", note="")
            assert recovery.export_erasures(bundle, journal, source, key, settings.attestation_key)[
                "erasure_count"
            ] == 1

            dump = bundle / "database.dump"
            original = dump.read_bytes()
            dump.write_bytes(original + b"corruption")
            with pytest.raises(recovery.RecoveryError, match="digest mismatch"):
                recovery.restore(bundle, journal, target, key, settings)
            dump.write_bytes(original)

            report = recovery.restore(bundle, journal, target, key, settings)
            assert report["database_sealed"]
            assert report["snapshot_counts"]["memories"] == 2
            assert len(report["verified_replay_signatures"]) == 1
            with psycopg.connect(target) as conn:
                assert conn.execute(
                    "SELECT content, status FROM memories ORDER BY content"
                ).fetchall() == [("", "tombstoned"), ("survives", "staged")]
                assert conn.execute("SELECT content FROM episodes").fetchone() == (None,)
            with pytest.raises(recovery.RecoveryError, match="must be empty"):
                recovery.restore(bundle, journal, target, key, settings)
        finally:
            admin.execute(sql.SQL("DROP DATABASE IF EXISTS {}").format(target_name))
            admin.execute(sql.SQL("DROP DATABASE IF EXISTS {}").format(source_name))
