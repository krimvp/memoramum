# 07 — Operations

The runtime shape of the service: the background machinery ("memory itself should have some maintenance"), the reference stack, observability, and a phased rollout.

---

## 1. Components

```
                       ┌────────────────────────────────────────────┐
  Slack events ──▶     │                MEMORAMUM                   │
  GitLab webhooks ──▶  │                                            │
                       │  Ingestion ──▶ episodes                    │
   agents (MCP) ◀──────┤  MCP facade ─┐                             │
   platform (REST) ◀───┤  REST facade ┼─▶ API core ──▶ Postgres     │
                       │              │     │   (memories, episodes,│
   review UI ◀─────────┤              │     │    events, scopes,    │
                       │       policy engine    policy)             │
                       │              │                             │
                       │  job queue ──▶ extraction workers          │
                       │            ──▶ consolidator                │
                       │            ──▶ sweeps (decay/TTL/erasure)  │
                       └────────────────────────────────────────────┘
```

- **Ingestion** is a platform integration outside the packaged service. It subscribes to surface event streams and registers episodes (refs always, verbatim by policy). It also feeds the **membership sync** used by retrieval-time access checks ([doc 05 §4](05-policy.md)).
- **Dev-time registration** — the personal `surface:ide` ([ADR-0012](adr/0012-dev-time-agent-surface.md)) has no platform-side subscriber; its MCP client pushes episodes directly via `memory_observe` ([doc 04 §1](04-agent-interface.md)) rather than through webhook-subscribed ingestion. Same write pipeline, lower `dev_observation` trust base.
- **API core** is the single enforcement point: both facades route through it. The runtime role has restricted grants. Database row-level security remains a possible additional control. REST callers authenticate with principal-bound bearer tokens ([ADR-0014](adr/0014-bearer-token-rest-auth.md)); MCP sessions get their principal pair from the launching surface integration ([ADR-0005](adr/0005-standalone-service-mcp.md)) or — connecting remotely over streamable HTTP — from the same bearer tokens, with the flow asserted per request ([ADR-0015](adr/0015-remote-mcp-streamable-http.md)).
- **Extraction workers** implement `agent_observed` learning: debounced background reflection over recent episodes per scope (the LangMem `ReflectionExecutor` pattern — accumulate, cancel-and-reschedule on new activity, run at conversation-lull; default debounce 30 min, cap 4 h). Extraction proposes candidates through the same write pipeline as any agent — policy applies identically.
- **Consolidator** — §2.
- **Sweeps** — the consolidator runs decay and TTL/archival jobs. Logical erasure verification runs within the erasure request.

### Hosted runtime

Use the [deployment guide](../deploy/README.md) for the single-organization
stack. A one-shot migration job precedes separate REST, streamable HTTP MCP and
worker processes ([ADR-0022](adr/0022-hosted-runtime.md)). Both HTTP facades
require explicit production credentials. Delegation needs an exact grant
([ADR-0020](adr/0020-fail-closed-hosted-authentication.md)). Keep stdio for
trusted local launchers. Both transports support [the modern and legacy MCP lifecycles](adr/0030-support-stateless-mcp-discovery.md). Production migrations bind each database to a distinct
organization. Every new pool connection and scheduled job checks that binding
([ADR-0029](adr/0029-bind-organization-to-database.md)).

A scheduled worker checks extraction every minute and consolidation daily by
default. Each successful job advances its own database schedule. Extraction
commits a scope's outputs and per-episode receipts in the same transaction
([ADR-0023](adr/0023-atomic-extraction-receipts.md)). Disabled extraction leaves
the backlog untouched. Hosted defaults use lexical and literal search, exact
matching and structured local PII analysis. Embeddings, extraction and reflection
can use independently configured model endpoints. Production rejects test providers.
When enabled, retention runs every five minutes by default. Extraction excludes
past-due excerpts and screens legacy content before processing. Reflection skips
expired, invalid and quarantined sources and commits per scope.
Failed extraction and reflection scopes leave healthy scopes free to finish.
Consolidation still attempts later phases, including expiry sweeps and hygiene,
after an earlier phase fails. A failed pass leaves its last success unchanged
and remains due for the next poll. Shutdown finishes an active pass and
skips new passes.

## 2. The consolidator

The system's "sleep-time" worker (Letta's sleep-time-agent insight, run as a service job rather than a second agent): memory quality is produced *offline*, so the hot path stays fast and dumb. Runs per-scope on a schedule (default nightly) plus event-triggered micro-runs (contradiction queued, staged threshold reached). It is `system:consolidator` — every action it takes is evented like any principal, and its outputs carry `origin_kind=consolidated` provenance naming the rule/prompt version that produced them.

| Job | What it does |
|---|---|
| **Dedupe/merge** | Embedding-neighborhood + lexical candidates within a scope → LLM judge → merge (successor memory `derived_from` both; predecessors deprecated). Mem0's ADD/UPDATE/NOOP decision, moved off the write path. |
| **Contradiction review** | Works the held-contradiction queue ([doc 03 §3](03-lifecycle.md)): weigh evidence, supersede / keep both with validity windows / escalate to human review. |
| **Status promotion** | Applies the reinforcement rules ([doc 03 §4](03-lifecycle.md)) — staged→active transitions batch here. |
| **Reflection/summarization** | Clusters of related `episodic` memories → distilled `semantic`/`procedural` candidates (Generative-Agents reflection). Candidates go through the write pipeline; `procedural` outputs default to `ask`. |
| **Decay & sweeps** | Recompute `R`, archive per the rules table in [doc 03 §5](03-lifecycle.md), enforce TTLs (tombstoning where policy demands). |
| **Hygiene** | Reclassification after classifier upgrades ([doc 06 §4](06-audit-privacy-security.md)), poisoning anomaly checks ([doc 06 §3](06-audit-privacy-security.md)), orphan/ghost-vector verification after erasures. |

The model reflector considers up to the 24 newest eligible rows in each scope.
An [atomic checkpoint](adr/0031-checkpoint-model-reflection.md) skips unchanged
successful batches, including empty ones. Changes to the selected source IDs,
model name, reflector version or minimum cluster size trigger another pass.
The interval applies to the deployment. Set cost limits at the provider,
especially when enabling a pairwise contradiction judge.

## 3. Reference stack

Decision recorded in [ADR-0004](adr/0004-postgres-reference-stack.md); summary:

| Concern | Choice | Why |
|---|---|---|
| Primary store | **Postgres 16+ with pgvector and pg_trgm** | Memories, episodes, events, scopes, policy in *one transactional store*: a write + its provenance + its event commit atomically. HNSW + tsvector + trigram give all three retrieval legs natively ([doc 04 §3](04-agent-interface.md), [ADR-0017](adr/0017-literal-retrieval-leg.md)). Validate throughput and index selectivity at the expected corpus size. |
| Queue | Postgres schedule and extraction receipts | Polling, per-job locking and retry without an external broker. |
| Policy engine | in-service evaluation over policy tables | ReBAC tables kept SpiceDB/OpenFGA-isomorphic; OPA sidecar as documented escape hatch ([doc 05 §2](05-policy.md), §4). |
| Facades | MCP server (stdio + streamable HTTP) + REST | [ADR-0005](adr/0005-standalone-service-mcp.md), [ADR-0015](adr/0015-remote-mcp-streamable-http.md). |
| Contradiction judge | System One `choice` question (`MEMORAMUM_JUDGE=jev`, key in `TYPESAFE_API_KEY`); exact matching by default | One ~0.5 s call per candidate with neighbors, calibrated probabilities instead of a written verdict, gated at 0.8 confidence, fails closed to `unrelated` ([doc 03 §3](03-lifecycle.md), [ADR-0019](adr/0019-system-one-contradiction-judge.md)). The service refuses to start without the key rather than failing at write time. |

**One operational note on the vector leg.** Every retrieval is filtered — by scope chain, status, trust floor ([doc 04 §3](04-agent-interface.md)) — and an HNSW scan applies those filters *after* the index walk, so a selective chain can exhaust the candidate list before it fills K and the leg silently under-returns. The deployment raises `hnsw.ef_search` for retrieval queries and, where the pgvector build offers it, turns on iterative index scans so the walk continues until enough rows survive the filter. This is recall of the index, not of the ranking: the [ADR-0016](adr/0016-absolute-relevance-admission.md) distance ceiling still decides what is relevant enough to keep.

**When to revisit** (the triggers table, so this doesn't ossify):

| Trigger | Move |
|---|---|
| Vector corpus or QPS outgrows pgvector (sustained p95 recall > ~150 ms at target K) | dedicated vector store (Qdrant) with `scope_id` payload filtering *inside* traversal; Postgres stays system-of-record |
| Multi-hop questions become common ("who owns the service dana's team deploys on Tuesdays?") and flat-fact retrieval visibly fails them | temporal knowledge graph layer (Graphiti-style entity/edge extraction) *on top of* episodes — the episode+provenance design was chosen to make this additive, not a migration |
| Multi-tenancy | tenant becomes a physical boundary (schema- or cluster-per-tenant), ReBAC moves to a real engine |
| Policy conditions outgrow the declarative shape | promote the OPA sidecar from escape hatch to standard path |
| Store-derived metrics snapshots ([ADR-0008](adr/0008-metrics-from-the-store.md)) get slow at event volume, or trend/alerting needs outgrow point-in-time reads | materialize the aggregates (rollup tables refreshed by a sweep), or put a time-series exporter in front of `GET /v1/metrics`; the endpoint shape stays |

## 4. Observability & SLOs

REST and MCP expose minimal `GET /livez` and `GET /readyz` responses.
Readiness requires a writable database, migrations, extensions and runtime
grants. Each process emits JSON completion logs. Configure OTLP HTTP/protobuf
for request and job traces, counts and duration histograms
([ADR-0021](adr/0021-operational-telemetry.md)). Alert on failing readiness,
error rates, latency and overdue `worker_schedule.last_success_at` values.

**Metrics that matter** (beyond standard service health) — computed from the store rather than from process counters, and served as one snapshot at `GET /v1/metrics` ([doc 04 §5](04-agent-interface.md); decision recorded in [ADR-0008](adr/0008-metrics-from-the-store.md)):

- *Retrieval quality*: recall-into-context rate that gets reinforced (useful-read ratio); staged-tier precision (fraction of staged memories eventually promoted vs archived — the health of the extraction pipeline); contradiction-queue depth and age.
- *Policy*: decisions by verdict per agent (a spike in `deny` = misconfigured agent or an attack; a spike in `ask` = user-fatigue risk); time-to-confirm for `ask`s.
- *Lifecycle*: tier population by scope family; decay-archive volume; median staged→active time.
- *Audit/compliance*: event-log lag, erasure-pipeline completion time (SLO: enumerate < 1 h, complete < 72 h), attestation coverage.
- *Cost*: consolidator tokens per scope; embedding volume; READ-event write amplification ([ADR-0006](adr/0006-log-reads.md) mitigations: batch per delivery, partition by month).

**Proposed targets** (validate against the deployment workload before committing to SLOs): context-block assembly p95 < 300 ms; `memory_recall` p95 < 500 ms; write-pipeline (with classification) p95 < 2 s (staging is async-tolerant); event durability = transactional with the write (no fire-and-forget audit).

## 5. Failure modes

| Failure | Behavior |
|---|---|
| Memory service down | Agents degrade to memoryless operation — surfaces must treat the context block as optional enrichment. MCP tools return explicit unavailability; the prompt contract tells agents to say "I can't check my memory right now," not to guess. |
| Policy engine unreachable | **Fail closed** for writes (queue and retry), fail closed for reads beyond the requesting principal's own `agent:*` scope. |
| Membership sync stale | Retrieval uses last-synced membership with a staleness bound (default 5 min); beyond the bound, private-trust-class scopes fail closed, others serve with staleness noted in the event. |
| Classifier/extraction model regression | Versions recorded in provenance; reclassification sweep + quarantine-by-activity available ([doc 06](06-audit-privacy-security.md)). |
| Contradiction judge unreachable or under-confident | **Fail closed** to `unrelated`: the write lands as it would with the `exact` judge, a warning is logged, no supersession happens. The held-contradiction queue, the `wrong` signal and the consolidator catch what the write path missed ([doc 03 §3](03-lifecycle.md)). |

## 6. Phased rollout

Use the numbered migrations packaged with the [reference implementation](adr/0007-python-reference-implementation.md).
The health endpoint retains the P5 core phase for compatibility. Check readiness
and the image digest when verifying hosted releases. Automated checks cover
the implementation. Repeat the [rollout checks](../deploy/REVIEW.md) with the
actual identity provider, model, cluster and workload before go-live.

| Phase | Scope | Exit criteria |
|---|---|---|
| **P1 — Remember & recall, audited** | Core store; episodes; `explicit_user_ask` writes only (`memory_remember`/`memory_recall`/`memory_status` + context block); scope tree + enrollment; full event log incl. READs; per-memory history + per-subject views. One surface (Slack), one agent. | Worked-scenario steps 1 (explicit variant), 6 demonstrable end-to-end. |
| **P2 — Lifecycle** | Staged tier + `llm_inferred` hot-path writes; reinforcement + decay + sweeps; supersession & contradiction handling; review UI for staged triage. | Staged→active promotions happening organically; contradiction demo (scenario step 5). |
| **P3 — Policy & promotion** | Full learning-policy engine (layers, strategies, `ask` flows); scope promotion with confirmations; PII pipeline; sensitivity ceilings & trust floors; user preference layer. | Scenario steps 3–4 across two scopes; policy simulation mode working. |
| **P4 — Background learning & cross-surface** | Extraction workers (`agent_observed`); consolidator full job set; second surface (MR-review agent) + subject scopes in anger; quarantine tooling; erasure pipeline hardened (attestation). | The full worked scenario, verbatim, across Slack + GitLab. |
| **P5 — Dev-time & module scopes** | `module` scope family + path-glob boundary config (`module_paths`); `mr → module` / `module → project` promotions; personal dev-time surface (`surface:ide`) with client-registered episodes (`memory_observe`); dev-time routing defaults. | The module-scope scenario: dev-time observation → shared scope; MR candidates across modules; `mr → module` promotion via `module_owner`; sibling-module contradiction isolation; a later MR surfacing only its own module's convention — runs as `tests/test_module_scenario.py`. |
| **P6 — Hosted identity** | [Issuer-signed access tokens](adr/0025-issuer-signed-http-identity.md) for both HTTP facades. | Reject invalid issuer, audience, expiry, revoked IDs and unauthorized delegation. Exercise key rotation. |
| **P7 — Model integrations** | [Optional embedding, extraction and reflection](adr/0026-openai-compatible-models.md) with offline vector rebuild. | Verify provider contracts over HTTP, reject malformed evidence and preserve provenance. Evaluate the selected model separately. |
| **P8 — Load and recovery** | [Mixed workloads](../deploy/benchmark/README.md), physical standby promotion and [erasure replay](adr/0027-seal-restore-until-erasure-replay.md). | Gate latency, retrieval and visibility on synthetic data. Reject read-only targets and damaged backups. Restore in isolation. |
| **P9 — Hosting** | [Helm](../deploy/helm/README.md), image scanning, dashboards and alerts. | Render release profiles and exercise the Compose stack with the collector. Reject fixable high and critical findings in the release image. |
| **P10 — Privacy operations** | [Minimize working copies](adr/0028-bound-private-working-copies.md) and record each cleanup. | Exercise structured screening, expiry, batch limits and atomic receipts. |

Deliberately **not** in scope until a trigger fires: knowledge-graph retrieval, multi-tenancy, cross-org sharing, agent-to-agent memory exchange outside shared scopes.

---

*End of the core design. See the [prior-art appendix](appendix-prior-art.md) for where these ideas were stolen from, and [docs/adr/](adr/) for the contested decisions.*
