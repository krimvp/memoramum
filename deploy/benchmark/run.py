"""Measure the synthetic workload against the real service and PostgreSQL."""

from __future__ import annotations

import argparse
import json
import math
import os
import random
import sys
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass
from threading import Barrier
from time import perf_counter
from uuid import uuid4

import psycopg
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict, make_conninfo

from memoramum.config import Settings
from memoramum.db import make_pool, migrate
from memoramum.principals import Flow, Principal
from memoramum.service import MemoryService

SYSTEM = Principal("system:benchmark")
MEMBER = Principal("user:member")
VISITOR = Principal("user:visitor")
SLACK = Principal("agent:slack", MEMBER.actor)
OUTSIDER = Principal("agent:slack", VISITOR.actor)
GITLAB = Principal("agent:review", MEMBER.actor)
ORG = "org:benchmark"
CHANNEL = "channel/benchmark"
PROJECT = "project/benchmark"
SLACK_FLOW = Flow(surface="slack", container=CHANNEL)
GITLAB_FLOW = Flow(surface="gitlab", container=PROJECT)
ORG_FLOW = Flow(surface="slack", container=ORG)

THRESHOLDS = {
    "context_p95_ms": 300,
    "recall_p95_ms": 500,
    "write_p95_ms": 2000,
    "min_recall_at_k": 1.0,
    "max_forbidden_hits": 0,
    "max_errors": 0,
}


@contextmanager
def isolated_service(dsn, embedder):
    if not conninfo_to_dict(dsn).get("dbname", "").endswith("_test"):
        raise ValueError(
            "MEMORAMUM_TEST_DATABASE_URL must explicitly name a dedicated *_test database"
        )

    with psycopg.connect(dsn, autocommit=True) as admin:
        # Keep extensions outside the disposable schema so concurrent runs
        # can use them and dropping this schema cannot remove them.
        namespaces = admin.execute(
            "SELECT n.nspname FROM pg_extension e JOIN pg_namespace n ON e.extnamespace=n.oid"
            " WHERE e.extname IN ('vector', 'pg_trgm') ORDER BY e.extname"
        ).fetchall()
        if len(namespaces) != 2:
            raise ValueError(
                "Install vector and pg_trgm in the dedicated test database first"
            )
        schema = f"benchmark_{uuid4().hex}"
        schema_id = sql.Identifier(schema)
        search_path = (
            sql.SQL(",")
            .join(
                map(sql.Identifier, [schema, *sorted({row[0] for row in namespaces})])
            )
            .as_string(admin)
        )
        # Set the path as a connection parameter so all pooled connections
        # and the migration use exactly the same schema.
        isolated_dsn = make_conninfo(dsn, options=f"-csearch_path={search_path}")
        with psycopg.connect(isolated_dsn, autocommit=True) as check:
            check.execute(sql.SQL("CREATE SCHEMA {}").format(schema_id))
            try:
                if check.execute("SELECT current_schema()").fetchone()[0] != schema:
                    raise RuntimeError("Unexpected benchmark search_path")
                check.execute(
                    sql.SQL(
                        "CREATE TABLE {}.schema_migrations ("
                        "name text PRIMARY KEY, applied_at timestamptz NOT NULL DEFAULT now())"
                    ).format(schema_id)
                )
                migrate(isolated_dsn)
                pool = make_pool(isolated_dsn)
                try:
                    pool.wait()
                    yield (
                        MemoryService(
                            pool,
                            Settings(
                                database_url=isolated_dsn,
                                org_scope_id=ORG,
                                embedder=embedder,
                            ),
                        ),
                        check.info.server_version,
                    )
                finally:
                    pool.close()
            finally:
                check.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(schema_id))


def remember(
    service, actor, flow, content, *, kind="semantic", origin="explicit_user_ask"
):
    result = service.remember(
        actor,
        flow,
        content=content,
        kind=kind,
        origin_kind=origin,
        categories=["process"],
    )
    if result["memory_id"] is None:
        raise RuntimeError(f"Synthetic write was rejected ({result['decision']})")
    return result["memory_id"]


@dataclass(frozen=True)
class Case:
    name: str
    actor: Principal
    flow: Flow
    query: str
    relevant: frozenset[str]
    forbidden_scope: str | None = None


def seed(service, background_rows):
    def scope(scope_id, family, **kwargs):
        service.create_scope(SYSTEM, scope_id=scope_id, family=family, **kwargs)

    scope(ORG, "org")
    for surface, container in [("slack", CHANNEL), ("gitlab", PROJECT)]:
        surface_id = f"surface:{surface}"
        scope(surface_id, "surface", parent_scope_id=ORG, surface=surface)
        scope(container, "container", parent_scope_id=surface_id, surface=surface)
    for user in (MEMBER, VISITOR):
        service.set_relation(SYSTEM, ORG, "member", user.actor)
    for flow, agent in [(SLACK_FLOW, SLACK), (GITLAB_FLOW, GITLAB)]:
        service.set_relation(SYSTEM, ORG, "reader_agent", agent.actor)
        service.set_relation(SYSTEM, flow.container, "member", MEMBER.actor)
        service.set_relation(SYSTEM, flow.container, "reader_agent", agent.actor)
        service.set_relation(SYSTEM, flow.container, "writer_agent", agent.actor)

    channel_fact = remember(
        service,
        SLACK,
        SLACK_FLOW,
        "Atlas release rollback uses the blue deployment slot",
    )
    shared_fact = remember(
        service,
        MEMBER,
        ORG_FLOW,
        "Production change freeze requires a release manager waiver",
    )
    project_fact = remember(
        service,
        GITLAB,
        GITLAB_FLOW,
        "GitLab merge requests require a signed migration plan",
    )
    cases = (
        Case(
            "channel_member",
            SLACK,
            SLACK_FLOW,
            "atlas release rollback blue deployment slot",
            frozenset({channel_fact}),
        ),
        Case(
            "channel_non_member",
            OUTSIDER,
            SLACK_FLOW,
            "atlas release rollback blue deployment slot",
            frozenset(),
            CHANNEL,
        ),
        Case(
            "channel_cross_surface",
            GITLAB,
            GITLAB_FLOW,
            "atlas release rollback blue deployment slot",
            frozenset(),
            CHANNEL,
        ),
        Case(
            "shared_cross_surface",
            GITLAB,
            GITLAB_FLOW,
            "production change freeze manager waiver",
            frozenset({shared_fact}),
        ),
        Case(
            "project_member",
            GITLAB,
            GITLAB_FLOW,
            "signed migration plan merge requests",
            frozenset({project_fact}),
        ),
    )

    channel_ids = {channel_fact}
    for index in range(background_rows):
        actor, flow = ((SLACK, SLACK_FLOW), (GITLAB, GITLAB_FLOW), (MEMBER, ORG_FLOW))[
            index % 3
        ]
        topic = (
            "incident triage",
            "dependency review",
            "capacity planning",
            "backup validation",
        )[index % 4]
        memory_id = remember(
            service,
            actor,
            flow,
            f"{topic} checklist item catalogue{index} requires an owner",
        )
        if flow == SLACK_FLOW:
            channel_ids.add(memory_id)
    with service.pool.connection() as conn:
        conn.execute("ANALYZE memories")
    return cases, channel_ids


def percentile(samples, quantile):
    if not samples:
        return None
    return sorted(samples)[math.ceil(len(samples) * quantile) - 1]


def result_metrics(kind, samples):
    latency = [
        ms for operation, ms, error in samples if operation == kind and error is None
    ]
    return {
        "samples": len(latency),
        **{f"p{p}_ms": percentile(latency, p / 100) for p in (50, 95, 99)},
    }


def exercise(service, cases, channel_ids, args):
    quality = {}
    forbidden_hits = 0
    recall_rates = []
    for case in cases:
        hits = service.recall(case.actor, case.flow, query=case.query, limit=args.limit)
        retrieved = {hit["id"] for hit in hits}
        recall = (
            len(case.relevant & retrieved) / len(case.relevant)
            if case.relevant
            else None
        )
        if recall is not None:
            recall_rates.append(recall)
        leaks = sum(hit["scope_id"] == case.forbidden_scope for hit in hits)
        forbidden_hits += leaks
        quality[case.name] = {
            "recall_at_k": recall,
            "forbidden_hits": leaks,
            "hits": len(hits),
        }

    ready = Barrier(args.readers + args.writers)

    # Every reader runs every case, including non-membership and cross-surface.
    def reader(worker):
        operations = [
            (operation, case) for case in cases for operation in ("recall", "context")
        ]
        random.Random(args.seed + worker).shuffle(operations)
        samples = []
        leaks = 0
        restricted_blocks = []
        ready.wait()
        for index in range(args.iterations):
            operation, case = operations[index % len(operations)]
            start = perf_counter()
            try:
                if operation == "recall":
                    hits = service.recall(
                        case.actor, case.flow, query=case.query, limit=args.limit
                    )
                else:
                    block = service.context_block(
                        case.actor, case.flow, focus=case.query
                    )
                    if case.forbidden_scope == CHANNEL:
                        restricted_blocks.append(set(block["memory_ids"]))
                if operation == "recall":
                    leaks += sum(
                        hit["scope_id"] == case.forbidden_scope for hit in hits
                    )
                samples.append((operation, (perf_counter() - start) * 1000, None))
            except Exception as error:  # noqa: BLE001 - record operation failures in the report
                samples.append(
                    (operation, (perf_counter() - start) * 1000, type(error).__name__)
                )
        return samples, leaks, restricted_blocks

    def writer(worker):
        samples = []
        created = set()
        ready.wait()
        for index in range(args.iterations):
            start = perf_counter()
            try:
                created.add(
                    remember(
                        service,
                        SLACK,
                        SLACK_FLOW,
                        f"Runbook checklist update stream{worker} revision{index} requires validation",
                    )
                )
                samples.append(("write", (perf_counter() - start) * 1000, None))
            except Exception as error:  # noqa: BLE001 - record operation failures in the report
                samples.append(
                    ("write", (perf_counter() - start) * 1000, type(error).__name__)
                )
        return samples, created

    start = perf_counter()
    with ThreadPoolExecutor(max_workers=args.readers + args.writers) as executor:
        readers = []
        writers = []
        for worker in range(max(args.readers, args.writers)):
            if worker < args.readers:
                readers.append(executor.submit(reader, worker))
            if worker < args.writers:
                writers.append(executor.submit(writer, worker))
        samples = []
        restricted_blocks = []
        for future in readers:
            worker_samples, leaks, blocks = future.result()
            restricted_blocks.extend(blocks)
            samples.extend(worker_samples)
            forbidden_hits += leaks
        for future in writers:
            worker_samples, created = future.result()
            samples.extend(worker_samples)
            channel_ids.update(created)
    forbidden_hits += sum(len(ids & channel_ids) for ids in restricted_blocks)
    elapsed = perf_counter() - start
    metrics = {
        operation: result_metrics(operation, samples)
        for operation in ("context", "recall", "write")
    }
    errors = {}
    for operation, _, error in samples:
        if error is not None:
            key = f"{operation}:{error}"
            errors[key] = errors.get(key, 0) + 1
    recall_at_k = sum(recall_rates) / len(recall_rates)
    checks = {
        f"{operation}_p95_ms": (
            values["p95_ms"] is not None
            and values["p95_ms"] < args.thresholds[f"{operation}_p95_ms"]
        )
        for operation, values in metrics.items()
    }
    checks.update(
        min_recall_at_k=recall_at_k >= args.thresholds["min_recall_at_k"],
        max_forbidden_hits=forbidden_hits <= args.thresholds["max_forbidden_hits"],
        max_errors=sum(errors.values()) <= args.thresholds["max_errors"],
    )
    return {
        "elapsed_seconds": elapsed,
        "successful_operations_per_second": (len(samples) - sum(errors.values()))
        / elapsed,
        "latency": metrics,
        "quality_cases": quality,
        "recall_at_k": recall_at_k,
        "forbidden_hits": forbidden_hits,
        "errors": errors,
        "checks": checks,
        "passed": all(checks.values()),
    }


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--background-rows", type=int, default=250)
    parser.add_argument("--readers", type=int, default=4)
    parser.add_argument("--writers", type=int, default=2)
    parser.add_argument(
        "--iterations", type=int, default=50, help="operations per worker"
    )
    parser.add_argument("--limit", type=int, default=8, help="k for deliberate recall")
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--embedder", choices=("none", "hash", "openai"), default="hash")
    parser.add_argument(
        "--thresholds",
        type=argparse.FileType("r"),
        help="JSON object of overrides for the built-in thresholds",
    )
    args = parser.parse_args(argv)
    if min(args.readers, args.writers) < 1 or args.iterations < 10:
        parser.error(
            "readers and writers must be positive, with at least 10 iterations each"
        )
    if args.background_rows < 0 or not 1 <= args.limit <= 100:
        parser.error(
            "background rows must be nonnegative and limit must be in [1, 100]"
        )
    overrides = {}
    if args.thresholds:
        with args.thresholds as threshold_file:
            try:
                overrides = json.load(threshold_file)
            except ValueError as error:
                parser.error(f"invalid threshold JSON ({error})")
    if (
        not isinstance(overrides, dict)
        or set(overrides) - THRESHOLDS.keys()
        or any(
            type(value) not in (int, float) or not math.isfinite(value) or value < 0
            for value in overrides.values()
        )
    ):
        parser.error(
            "threshold overrides must use known keys and finite nonnegative numbers"
        )
    args.thresholds = THRESHOLDS | overrides
    return args


def main():
    args = parse_args()
    dsn = os.environ.get("MEMORAMUM_TEST_DATABASE_URL")
    if not dsn:
        raise SystemExit(
            "Set MEMORAMUM_TEST_DATABASE_URL to a dedicated *_test database"
        )
    try:
        with isolated_service(dsn, args.embedder) as (service, server_version):
            cases, channel_ids = seed(service, args.background_rows)
            report = exercise(service, cases, channel_ids, args)
    except psycopg.Error as error:
        raise SystemExit(f"Benchmark database error ({type(error).__name__})") from None
    except ValueError as error:
        raise SystemExit(str(error)) from None
    print(
        json.dumps(
            {"configuration": vars(args), "postgres_version": server_version, **report},
            indent=2,
            sort_keys=True,
        )
    )
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    sys.exit(main())
