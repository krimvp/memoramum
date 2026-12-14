"""Regression coverage for the benchmark's inputs and isolated workload."""

import os
import runpy
from pathlib import Path

import psycopg
import pytest


@pytest.fixture(scope="module")
def benchmark():
    return runpy.run_path(str(Path(__file__).parents[1] / "deploy/benchmark/run.py"))


def test_benchmark_rejects_non_test_database(benchmark):
    with (
        pytest.raises(ValueError, match="dedicated"),
        benchmark["isolated_service"]("dbname=customer", "none"),
    ):
        pytest.fail("benchmark should reject the database before connecting")


def test_benchmark_reports_nearest_rank_percentiles(benchmark):
    samples = [("recall", float(ms), None) for ms in range(1, 21)]
    samples += [("recall", 100.0, "PoolTimeout"), ("write", 5.0, None)]
    assert benchmark["result_metrics"]("recall", samples) == {
        "samples": 20,
        "p50_ms": 10.0,
        "p95_ms": 19.0,
        "p99_ms": 20.0,
    }


def test_benchmark_mixed_workload(pool, benchmark):
    # The fixture has already migrated, including the two shared extensions.
    args = benchmark["parse_args"](
        [
            "--background-rows",
            "6",
            "--readers",
            "2",
            "--writers",
            "1",
            "--iterations",
            "10",
        ]
    )
    dsn = os.environ.get(
        "MEMORAMUM_TEST_DATABASE_URL",
        "postgresql://memoramum:memoramum@127.0.0.1:5432/memoramum_test",
    )
    with benchmark["isolated_service"](dsn, args.embedder) as (service, _):
        cases, channel_ids = benchmark["seed"](service, args.background_rows)
        report = benchmark["exercise"](service, cases, channel_ids, args)
        with service.pool.connection() as conn:
            schema = conn.execute("SELECT current_schema() AS name").fetchone()["name"]
    assert {name: result["samples"] for name, result in report["latency"].items()} == {
        "context": 10,
        "recall": 10,
        "write": 10,
    }
    assert report["errors"] == {}
    assert report["recall_at_k"] == 1
    assert report["forbidden_hits"] == 0
    with psycopg.connect(dsn) as conn:
        assert conn.execute("SELECT to_regnamespace(%s)", (schema,)).fetchone() == (
            None,
        )
