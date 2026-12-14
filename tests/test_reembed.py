"""Re-embedding exercises real PostgreSQL locks, keyset paging and rollback."""

from uuid import UUID

import psycopg
import pytest

from conftest import SYSTEM
from memoramum.embedding import DIM
from memoramum.model_provider import ModelProviderError
from memoramum.reembed import rebuild_embeddings


OLD = [1.0, *([0.0] * (DIM - 1))]
NEW = [0.0, 1.0, *([0.0] * (DIM - 2))]
SCOPE = "channel/REEMBED"


class RecordingEmbedder:
    def __init__(self, fail_on=None):
        self.fail_on = fail_on
        self.calls = []

    def embed(self, text):
        self.calls.append(text)
        if text == self.fail_on:
            raise ModelProviderError("test model failure")
        return NEW


def test_rebuild_is_atomic_and_omits_ineligible_content(svc, pool):
    svc.create_scope(SYSTEM, scope_id=SCOPE, family="container",
                     parent_scope_id="workspace/T024B", surface="slack")
    with pool.connection() as conn, conn.transaction(force_rollback=True):
        first, second, expired, tombstone, quarantined = [UUID(int=i) for i in range(1, 6)]
        cur = conn.cursor()
        cur.executemany(
            "INSERT INTO memories(id, scope_id, kind, status, content, expires_at, content_embedding)"
            " VALUES (%s, %s, 'semantic', %s, %s, %s, %s::vector)",
            [
                (first, SCOPE, "active", "rebuild first", None, str(OLD)),
                (second, SCOPE, "active", "rebuild backfilled", None, None),
                (expired, SCOPE, "active", "do not send expired", "2000-01-01", str(OLD)),
                (tombstone, SCOPE, "tombstoned", "do not send tombstoned", None, str(OLD)),
                (quarantined, SCOPE, "staged", "do not send quarantined", None, str(OLD)),
            ],
        )
        request = cur.execute(
            "INSERT INTO quarantine_requests(predicate, requested_by)"
            " VALUES ('{}', 'system:test') RETURNING id"
        ).fetchone()["id"]
        cur.execute(
            "INSERT INTO quarantine_items (request_id, memory_id) VALUES (%s, %s)",
            (request, quarantined),
        )

        def vectors():
            return [row["content_embedding"] for row in cur.execute(
                "SELECT content_embedding FROM memories WHERE scope_id = %s ORDER BY id", (SCOPE,)
            )]

        before = vectors()
        failing = RecordingEmbedder(fail_on="rebuild backfilled")
        with pytest.raises(ModelProviderError, match="test model failure"):
            rebuild_embeddings(conn, failing, batch_size=1)
        assert failing.calls == ["rebuild first", "rebuild backfilled"]
        assert vectors() == before

        provider = RecordingEmbedder()
        assert rebuild_embeddings(conn, provider, batch_size=1) >= 2
        test_inputs = [text for text in provider.calls
                       if text.startswith(("rebuild ", "do not send "))]
        assert test_inputs == ["rebuild first", "rebuild backfilled"]
        first_vector, second_vector, *excluded = vectors()
        assert first_vector != before[0]
        assert first_vector == second_vector
        assert excluded == [None, None, None]


def test_busy_database_fails_before_embedding(pool):
    with pool.connection() as reader, pool.connection() as rebuild:
        reader.execute("SELECT id FROM memories LIMIT 1")
        embedder = RecordingEmbedder()
        with pytest.raises(psycopg.errors.LockNotAvailable):
            rebuild_embeddings(rebuild, embedder)
        assert embedder.calls == []
