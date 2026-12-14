# Synthetic performance and retrieval validation

Run from the repository root with the installed project and a dedicated
PostgreSQL database ending in `_test`. The benchmark role needs permission to
create a schema. Install both extensions in a persistent schema such as
`public` before launching the benchmark.

```sh
psql "$MEMORAMUM_TEST_DATABASE_URL" -v ON_ERROR_STOP=1 \
  -c 'CREATE EXTENSION IF NOT EXISTS vector' \
  -c 'CREATE EXTENSION IF NOT EXISTS pg_trgm'
python deploy/benchmark/run.py > benchmark.json
```

The runner applies migrations in a uniquely named schema and drops that schema
when it exits normally or after a handled failure. Each run seeds invented
Slack channel, GitLab project and organization memories through the normal
write service. It checks deliberate recall against expected memory IDs for
channel members, organization members on another surface and project members.
It checks both recall paths for channel-scope leaks to a nonmember and to a
different surface. The timed workload mixes deliberate recall, context block
assembly and writes through the same service entry points as REST and MCP.

| Flag | Default | Controls |
| --- | ---: | --- |
| `--background-rows` | 250 | Additional memories, distributed across the three scopes |
| `--readers` | 4 | Concurrent recall and context workers |
| `--writers` | 2 | Concurrent write workers |
| `--iterations` | 50 | Operations per worker |
| `--limit` | 8 | Results per deliberate recall, including recall@k |
| `--seed` | 42 | Per-reader operation order |
| `--embedder` | hash | Local hash vectors, lexical-only `none`, or opt-in `openai` |
| `--thresholds` | built-in | Path to a JSON object overriding individual thresholds |

To compare with an approved endpoint, set the [embedding variables](../models.md)
and pass `--embedder openai`. Start with `--background-rows 0 --readers 1 --writers 1 --iterations 10`.
This sends synthetic text to the endpoint and may incur charges. Use an isolated
test configuration with other providers disabled. The small relevance fixture
checks known facts and permission boundaries. Evaluate domain-specific relevance
on a separate labeled corpus before choosing a model.

Successful operation latencies use nearest-rank p50, p95 and p99 and include
pool acquisition, policy evaluation, PostgreSQL transactions and audit writes.
Recall@k is the mean over the positive query cases. The negative cases report
forbidden hits separately. The JSON includes sample counts, errors by operation
and type, throughput, thresholds, per-case relevance results and gate outcomes.
A gate failure sets exit status 1.

The defaults require `context_p95_ms` below 300, `recall_p95_ms` below 500,
`write_p95_ms` below 2000, `min_recall_at_k` at 1.0, `max_forbidden_hits` at 0,
and `max_errors` at 0. For a larger workload, increase both row count and
concurrency and use enough operations per worker for tail percentiles. Use the
same configuration when comparing revisions. These measurements cover the
in-process service and local embedding modes. HTTP transport, hosted model
latency, deployment hardware, and production-corpus relevance require their own
measurements.

## Reference measurements

Measured with PostgreSQL 16.2 and the local hash embedder. The seed includes
three relevance fixtures in addition to the configured background rows.

| Seeded memories | Reader / writer workers | Operations per worker | Context p95 | Recall p95 | Write p95 | Successful ops/s |
| ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 253 | 4 / 2 | 50 | 76.0 ms | 69.8 ms | 125.1 ms | 93.1 |
| 1,003 | 8 / 4 | 100 | 183.3 ms | 174.7 ms | 268.5 ms | 80.2 |

Both runs passed every gate with recall@8 of 1.0, zero forbidden hits and
zero operation errors. The second row used:

```sh
python deploy/benchmark/run.py --background-rows 1000 --readers 8 --writers 4 --iterations 100
```
