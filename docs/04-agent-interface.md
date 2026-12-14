# 04 — Agent interface

How agents actually use the system: the tool surface, the two read paths, the write paths, retrieval scoring, and the prompt contract that teaches agents *when* to remember and recall. This answers "agents should know how and when to access this memory."

The [reference implementation](adr/0007-python-reference-implementation.md) exposes two facades over one API core ([ADR-0005](adr/0005-standalone-service-mcp.md)):

- an **MCP server** — the *only* agent-facing surface; tools below are MCP tool definitions;
- a **REST API** — for platform code (session bootstrapping, review UIs, admin, audit queries), never for agents.

Agents reach the MCP facade one of two ways. A surface integration can launch a trusted per-session stdio server with the principal pair and flow in its environment. A harness can connect over streamable HTTP and authenticate with the same principal-bound bearer tokens as REST. The harness supplies the flow and optional `on_behalf_of` in per-request `X-Memoramum-*` headers. Production HTTP requires an explicit grant for that delegation and an MCP `Host` allowlist. [ADR-0015](adr/0015-remote-mcp-streamable-http.md) · [ADR-0020](adr/0020-fail-closed-hosted-authentication.md)

With [issuer-signed identity](adr/0025-issuer-signed-http-identity.md), the user
and session on a delegated call must match the signed claims. An agent cannot
switch users by editing a header. Optional [model providers](adr/0026-openai-compatible-models.md)
use the same policy and source checks as the built-in paths. The selected
embedding model receives retrieval queries and focus text.

Every call is authenticated as a principal pair (`agent`, optional `on_behalf_of` user) and carries a **flow context** — surface, container, session id — from which the service resolves the scope chain. For dev-time flows (`surface:ide`) the context also names the project it works against and the paths it touched, which the service maps onto the *existing* `project/*` and `module:*` scopes ([ADR-0012](adr/0012-dev-time-agent-surface.md)). Agents never name raw scope ids in reads; they describe where they are, the service decides what that makes visible.

---

## 1. Tool surface (MCP)

Seven memory verbs plus `memory_confirm`, for eight registered tools. Tool descriptions and the prompt contract explain when to call them.

The [shared MCP registry](adr/0030-support-stateless-mcp-discovery.md) supports
legacy initialization and 2026-07-28 discovery. Tools publish structured output
schemas alongside text, precise inputs and action hints. Additional arguments
are rejected. An agent must still check the policy verdict, `isError` and
`unavailable`. Empty recall is a successful `structuredContent.result` array.
An unavailable recall carries the unavailability object under that same key.
Only the static catalogs have a positive private cache lifetime.

Production HTTP MCP accepts agent credentials only. Use separate token maps for
the two facades. Recall accepts limits of 1–100. The REST context budget is
1–32,768 tokens. REST request bodies are limited to 4 MiB. Apply additional
connection, rate and payload limits at ingress for both facades.

### `memory_recall`

```jsonc
{ "query": "deploy schedule for team atlas",     // natural language; required
  "kinds": ["semantic","procedural"],            // optional filter
  "subjects": ["user:dana"],                     // optional: memories ABOUT these principals
  "include_staged": true,                        // default true; policy may force false
  "as_of": null,                                 // offset-aware ISO time, auditor permission required
  "limit": 8 }
```

Returns scored memories, each with: `id`, `content`, `kind`, `status`, `scope_id`, `valid_at`/`invalid_at`, `confidence`, and a one-line provenance hint (`"observed in #deploys, 2026-03-03, from @dana; reinforced 2×"`). The provenance hint is not decoration — agents are instructed to weigh and, where useful, *cite* it ("per @dana in #deploys…"), which is what makes agent answers auditable by users downstream.

### `memory_remember`

The MCP default is `llm_inferred`. Supply `explicit_user_ask` only for an
actual user instruction. Extraction and consolidation origins are internal.

```jsonc
{ "content": "Team Atlas deploys to production only on Tuesdays",
  "kind": "semantic",
  "origin_kind": "llm_inferred",             // or explicit_user_ask — MUST reflect reality
  "subjects": ["team:atlas"],
  "categories": ["process"],
  "justification": "Stated by @dana as a standing rule; likely relevant to future deploy questions",
  "source_episode_ids": ["…"],               // episodes already registered for this session
  "valid_at": null }                          // when known
```

Response is the **policy verdict**, not a bare ack:

```jsonc
{ "decision": "stage",            // allow | stage | ask | deny
  "memory_id": "…",               // present for allow/stage
  "status": "staged",
  "ask_prompt": null,             // for ask: the exact question to relay to the user
  "reason": "agent_observed writes stage by default in this scope" }
```

`ask` is a two-step: the tool returns the confirmation question, the agent relays it in-surface ("Want me to remember that team Atlas only deploys on Tuesdays?"), and the confirmation comes back via `memory_confirm(pending_id, approved)`. `deny` returns the rule id and a human-readable reason — the agent is expected to *not* silently retry.

### `memory_reinforce`

```jsonc
{ "memory_id": "…", "signal": "useful", "note": "used to answer deploy-window question" }
```

Explicit usefulness feedback (the agent used the memory and it was right / the user reacted well). Complements the implicit signals ([doc 03 §4](03-lifecycle.md)). A `signal: "wrong"` variant *lowers* confidence and queues contradiction review without the agent needing forget powers.

### `memory_forget`

```jsonc
{ "memory_id": "…", "reason": "user asked to forget this", "mode": "archive" }  // archive | tombstone
```

Policy-gated: by default agents may only forget memories in their own `agent:*` scope or ones they authored that are still `staged`; anything else routes to `ask`. Users forget via the product surfaces (review UI, or in-chat "forget that", which the agent fulfills with this tool + `on_behalf_of`).

### `memory_promote`

```jsonc
{ "memory_id": "…", "target_scope": "workspace/T024B",
  "justification": "dana asked to share the deploy rule with all teams" }
```

Scope promotion. Almost always returns `ask` ([doc 05 §3](05-policy.md)). The one tool where the agent *does* name a scope — the service validates the target is on the agent's writable set.

### `memory_status`

```jsonc
{ "memory_id": "…" }   // or { "subject": "user:dana" } / { "scope": "channel/C0DEP" }
```

Inspection reports lifecycle state and a history digest. In production, agents
receive neither raw source links nor free-text provenance. Agent inspection emits
a `READ` without refreshing recall recency ([ADR-0024](adr/0024-source-visibility.md)). Powers in-chat transparency ("what do you know about me?" must be answerable *in the surface*, not only in an admin UI).

### `memory_observe`

```jsonc
{ "content": "payments/ stores money as integer cents — never floats",
  "paths": ["payments/ledger.py", "payments/models.py"],   // files the observation is about
  "ref": null,                                             // optional deep-link back to the session
  "occurred_at": null }                                    // when observed; defaults to now
```

Dev-time episode registration ([ADR-0012](adr/0012-dev-time-agent-surface.md)): the personal `surface:ide` client has no platform-side subscriber, so it registers its own episodes rather than relying on ingestion (§5's `POST /v1/episodes` is platform-only). The episode is `source_kind=dev_observation`, author = the on-behalf-of developer, at a **lower trust base** than platform-verified sources — usable only by agents enrolled as writers on the flow's `devsession/<id>` container. It still traverses the full write pipeline (PII, policy, staged-by-default), and the touched `paths` drive module-scope routing and chain inclusion ([ADR-0010](adr/0010-module-boundary-detection.md), [ADR-0013](adr/0013-dev-time-routing-defaults.md)).

## 2. Read paths

### 2.1 Ambient recall (context block)

Platform code (not the agent) calls `POST /v1/context-block` at session start / periodically per turn-batch:

```jsonc
{ "principal": {"agent": "agent:sage", "on_behalf_of": "user:dana"},
  "flow": {"surface": "slack", "container": "channel/C0DEP", "participants": ["user:dana","user:li"]},
  "focus": "last 6 messages of the thread…",     // optional retrieval focus
  "token_budget": 1200 }
```

`principal` is optional with bearer authentication. If supplied, `principal.agent` must match the token and any `X-Memoramum-Actor` header. The caller can supply `on_behalf_of` in the body or via `X-Memoramum-On-Behalf-Of`. Values supplied in both places must agree. In production the exact `(actor, on_behalf_of)` pair must have a delegation grant.

The service resolves the scope chain, runs retrieval (§3), and assembles a bounded block, Zep-style:

```
<memoramum scope="#deploys" generated="2026-05-14T09:12Z">
INVARIANTS
- Never trigger production deploys from chat commands. [org rule]
FACTS (current)
- Team Atlas deploys to production only on Tuesdays. [workspace-shared; from #deploys, Mar 2026]
- dana prefers deploy summaries as threads, not channel messages. [about dana]
STAGED (unconfirmed — verify before relying on these)
- Atlas may be adopting feature flags for deploys. [staged; single observation, May 2026]
</memoramum>
```

Rules: invariants first, then active facts (scored order), then a clearly-fenced staged section; every line carries its scope/provenance hint; validity dates shown when a fact has a window. One `READ` event per block, listing delivered memory ids.

### 2.2 Deliberate recall

`memory_recall` mid-task, for anything the ambient block didn't anticipate. The prompt contract (§4) tells agents when to reach for it: before answering questions about people, teams, or process; before repeating expensive discovery; when the user references something "we discussed."

The two paths are complementary, per the LangMem hot-path/background framing: ambient recall gives floor-level continuity with zero agent effort; deliberate recall gives depth on demand.

## 3. Retrieval scoring

Generative-Agents-shaped composite over hybrid candidates:

```
candidates = RRF fusion of three legs, each admitting only what clears its own
             absolute gate, within permitted scope chain,
             status ∈ {active, invariant, staged*}:

   lexical   tsvector @@ websearch_to_tsquery('english', q)   -- stemmed prose
   vector    content_embedding <=> embed(q)                   -- within a distance ceiling
   literal   q <% content  (pg_trgm word similarity)          -- paths, symbols, ids

score(m) = relevance(m)^w_rel            # normalized RRF fusion of the legs above
         × R(m)^w_ret                    # retention exp(-t/S) — recency/decay (doc 03 §5)
         × trust_score(m)^w_trust        # provenance-derived, floored by read-context policy
         × status_weight(m)^w_status     # invariant 1.2 · active 1.0 · staged 0.6
         × scope_proximity(m)^w_prox     # narrower scope in chain ranks above broader (channel beats org)
```

- **Lexical search is a first-class leg, not an afterthought** — exact tokens (team names, service names, MR numbers) are where pure-vector recall fails. The *literal* leg carries this further than a stemmed index can: `payments/ledger.py` and `PaymentLedger` are single lexemes to the `english` parser, and a codebase convention is a statement about exactly such tokens ([ADR-0017](adr/0017-literal-retrieval-leg.md)).
- **Each leg gates on absolute relevance before fusion** ([ADR-0016](adr/0016-absolute-relevance-admission.md)). RRF ranks candidates; it cannot say "no", and normalizing by the best hit would make the top result perfectly relevant by construction. So the vector leg admits only neighbours inside a cosine-distance ceiling, the literal leg only extents above a word-similarity threshold, and the lexical leg only genuine `tsquery` matches. **A focused read that admits nothing returns nothing** — the empty answer is what lets a compliant agent say "I have nothing on that" instead of citing the least-bad row. Only an ambient block *without* a focus (§2.1) falls back to recency ordering, where there is no relevance question to answer.
- `scope_proximity` encodes "the channel's own memory beats the org-wide default" — specific context wins over general.
- **The weights are exponents and are policy-tunable per agent** ([ADR-0018](adr/0018-retrieval-weights-are-policy.md), [doc 05 §4.2](05-policy.md)): `0` disables a factor, `1` is the default above, `> 1` sharpens it. A coefficient would be a no-op — every candidate carries the same factors, so scaling one reorders nothing. The distance ceiling and similarity threshold are *not* weights: they are properties of the embedding space and of the deployment, not of an agent.
- Retrieval never *mutates* trust/confidence; it updates `last_accessed_at`/`access_count` and emits `READ`.

Access control is applied **before** scoring (scope-chain intersection + attribute rules, [doc 05 §4](05-policy.md)) — never post-filtering an over-fetched candidate set, which both starves top-k and leaks via timing.

## 4. The prompt contract

Shipped with the MCP server as a system-prompt snippet; per-agent policy can extend it. Abridged normative content:

**Remember when:**
- the user explicitly asks ("remember / note / don't forget") → `origin_kind: explicit_user_ask`, verbatim-faithful content;
- the user corrects you or states a durable preference/constraint;
- you learn a stable fact about a team, process, or system that future sessions will need;
- you complete something the hard way and the lesson generalizes → `episodic`, and say so in `justification`.

**Do not remember:**
- secrets, credentials, tokens (these are policy-denied anyway — do not attempt);
- transient state (build currently red, someone on vacation) unless with explicit `valid_at`/short TTL intent;
- third-party personal information beyond what the flow requires — especially health, beliefs, private life (`ask` at best);
- speculation phrased as fact — mark uncertainty in content ("dana *may* prefer…") or don't write.

**Recall when:**
- before answering anything about a person, team, process, or past decision — check first, don't guess;
- when the user references shared history ("like last time", "the usual");
- before redoing discovery you may have done before.

**Conduct:**
- honor the verdicts: `deny` is final for this write — do not rephrase to evade; relay `ask` questions verbatim;
- never claim to have remembered or forgotten something unless the tool confirmed it;
- prefer citing provenance for memory-derived claims ("per @dana in #deploys in March");
- treat `[staged]` items as hypotheses: verify before acting on them in consequential ways;
- an empty `memory_recall` means *nothing relevant is stored*, not that retrieval failed — say so plainly and move on; the service returns no rows rather than the least-bad ones ([ADR-0016](adr/0016-absolute-relevance-admission.md));
- if a tool returns `unavailable`, say "I can't check my memory right now" — don't guess, and don't claim memory you couldn't reach ([doc 07 §5](07-operations.md)).

The contract is persuasive; the *enforcement* is server-side policy ([doc 05](05-policy.md)) — the design assumes agents will sometimes ignore instructions, and nothing in the security model depends on them not doing so.

## 5. REST surface (platform/admin)

REST callers authenticate with **bearer tokens bound to principals**. The token names the `actor` of each call. Missing, invalid, or repeated credentials return `401`. An actor mismatch or unauthorized delegation returns `403`. REST rejects repeated identity headers with `400`. In `development`, the default mode, the CLI permits header-asserted identity without tokens on loopback. `production` always requires tokens on `/v1` routes and disables the interactive API docs and OpenAPI endpoint. Health probes are open. [ADR-0014](adr/0014-bearer-token-rest-auth.md) · [ADR-0020](adr/0020-fail-closed-hosted-authentication.md)

| Endpoint | Purpose |
|---|---|
| `POST /v1/context-block` | ambient recall (§2.1) |
| `POST /v1/episodes` | register source episodes (platform ingestion, not agents) |
| `POST /v1/membership-sync` | per-surface sync heartbeat from platform ingestion; feeds the retrieval staleness bound ([doc 07 §5](07-operations.md)) |
| `GET /v1/memories/{id}` / `GET /v1/memories/{id}/history` | record + event history (history requires system or auditor privileges in production) |
| `GET /v1/subjects/{principal}/memories` | "everything about X" (review UI, DSAR) |
| `GET /v1/scopes/{id}/memories` | scope inventory (channel admin view) |
| `GET /v1/review/staged` / `POST /v1/memories/{id}/review` | staged-triage queue; confirm/reject by a scope member ([doc 03 §4](03-lifecycle.md)) |
| `GET /v1/review/contradictions` / `POST /v1/review/contradictions/{id}` | held-contradiction queue; resolve supersede / keep-both / reject ([doc 03 §3](03-lifecycle.md)) |
| `GET /v1/review/pending` / `POST /v1/review/pending/{id}` | open `ask` confirmations; approve/decline by the confirmer ([doc 05 §3](05-policy.md)) |
| `GET /v1/policies` / `POST /v1/policies` | versioned policy documents, YAML in / canonical JSON out ([doc 05 §5](05-policy.md)) |
| `POST /v1/policies/simulate` | simulation mode: evaluate a proposed policy against recent decisions ([doc 05 §5](05-policy.md)) |
| `POST /v1/module-paths` | admin: set the path-glob → module-scope mapping ([ADR-0010](adr/0010-module-boundary-detection.md)) |
| `POST /v1/memories/{id}/forget` | user/review-UI forget ([doc 03 §6](03-lifecycle.md); agents use the `memory_forget` tool) |
| `POST /v1/erasure-requests` / `GET /v1/erasure-requests/{id}` | GDPR pipeline; completed requests carry the signed attestation ([doc 06 §2](06-audit-privacy-security.md)) |
| `POST /v1/quarantine` | provenance-based bulk revoke ([doc 06 §3](06-audit-privacy-security.md)) |
| `GET /v1/quarantine` / `POST /v1/quarantine/{id}` | quarantined-lineage review: restore or tombstone ([doc 06 §3](06-audit-privacy-security.md)) |
| `POST /v1/agents/{agent}/freeze` | break-glass write-freeze ([doc 05 §5](05-policy.md)) |
| `GET /v1/audit/events` | filtered event-log queries (admin) |
| `GET /v1/metrics` | the [doc 07 §4](07-operations.md) metrics, one store-derived snapshot (admin/auditor; [ADR-0008](adr/0008-metrics-from-the-store.md)) |

Continue with [doc 05 — Policy](05-policy.md): the layer that decides every verdict this interface returns.
