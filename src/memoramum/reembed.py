"""Offline maintenance command to replace stored vectors in one transaction."""

from __future__ import annotations

import argparse

import psycopg
from psycopg.rows import dict_row

from .config import settings_from_env
from .db import check_organization
from .embedding import Embedder, make_embedder
from .model_provider import ModelProviderError
from .retrieval import NOT_QUARANTINED


_ELIGIBLE = (
    "m.content IS NOT NULL AND m.status <> 'tombstoned'"
    " AND (m.expires_at IS NULL OR m.expires_at > clock_timestamp())"
    f" AND {NOT_QUARANTINED}"
)


def rebuild_embeddings(conn, embedder: Embedder, *, batch_size: int = 100) -> int:
    """Replace vectors with all runtime readers and writers stopped."""
    if not 1 <= batch_size <= 1000:
        raise ValueError("batch size must be from 1 to 1000")

    rebuilt = 0
    with conn.transaction(), conn.cursor(row_factory=dict_row) as cur:
        # Fail fast before calling the provider if active transactions still use the data.
        cur.execute("LOCK TABLE memories, quarantine_items IN ACCESS EXCLUSIVE MODE NOWAIT")
        last_id = None
        while True:
            if last_id is None:
                rows = cur.execute(
                    "SELECT id FROM memories ORDER BY id LIMIT %s", (batch_size,)
                ).fetchall()
            else:
                rows = cur.execute(
                    "SELECT id FROM memories WHERE id > %s ORDER BY id LIMIT %s",
                    (last_id, batch_size),
                ).fetchall()
            if not rows:
                break
            for row in rows:
                last_id = row["id"]
                # Check immediately before sending content because a TTL can expire
                # while an earlier row is waiting for its provider response.
                source = cur.execute(
                    f"SELECT m.content FROM memories m WHERE m.id = %s AND {_ELIGIBLE}",
                    (last_id,),
                ).fetchone()
                if source is None:
                    continue
                vector = embedder.embed(source["content"])
                cur.execute(
                    "UPDATE memories SET content_embedding = %s::vector WHERE id = %s",
                    (str(vector) if vector is not None else None, last_id),
                )
                rebuilt += vector is not None

        # Clear old-space vectors for all excluded rows, including those that expired
        # while the rebuild was running, so later review cannot expose stale vectors.
        cur.execute(
            "UPDATE memories AS m SET content_embedding = NULL"
            f" WHERE m.content_embedding IS NOT NULL AND NOT ({_ELIGIBLE})"
        )
    return rebuilt


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--batch-size", type=int, default=100, metavar="N",
                        help="rows per keyset page (1–1000, default 100)")
    args = parser.parse_args()
    if not 1 <= args.batch_size <= 1000:
        parser.error("--batch-size must be from 1 to 1000")
    try:
        settings = settings_from_env()
        if settings.embedder not in ("openai", "hash"):
            parser.error("select an embedding provider using MEMORAMUM_EMBEDDER")
        embedder = make_embedder(settings.embedder)
    except ValueError as exc:
        # Settings may incorporate sensitive values. Report only known-safe text.
        if str(exc).startswith(("MEMORAMUM_EMBEDDING_", "invalid MEMORAMUM_EMBEDDING_",
                                "could not read MEMORAMUM_EMBEDDING_",
                                "set only one of MEMORAMUM_EMBEDDING_")):
            parser.error(str(exc))
        parser.error("invalid runtime configuration")

    try:
        with psycopg.connect(settings.database_url, autocommit=True, connect_timeout=5) as conn:
            check_organization(conn, settings.production_org)
            rebuilt = rebuild_embeddings(conn, embedder, batch_size=args.batch_size)
    except ModelProviderError as exc:
        raise SystemExit(f"re-embedding failed: {exc}") from None
    except psycopg.Error as exc:
        raise SystemExit(
            f"re-embedding failed ({type(exc).__name__}, SQLSTATE {exc.sqlstate})"
        ) from None
    print(f"re-embedded {rebuilt} memories")


if __name__ == "__main__":
    main()
