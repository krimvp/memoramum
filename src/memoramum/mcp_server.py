"""MCP facade (ADR-0005): the only agent-facing surface.

P4 completes the doc 04 §1 tool surface: the six verbs —
memory_remember, memory_recall, memory_reinforce, memory_forget,
memory_promote, memory_status — plus memory_confirm (the closing half of
every `ask`), and the prompt contract of doc 04 §4 as an MCP prompt. P5
adds the seventh verb, memory_observe: the dev-time episode-registration
path for personal agents whose surface has no platform-side subscriber
(ADR-0012).

One tool registry, two transports (ADR-0015):

**stdio** — one server process, one session context: the principal pair
and the flow (surface, container, participants) come from the environment
the surface integration launches the server with. Agents therefore never
name raw scope ids — they describe nothing; the launcher already did
(doc 04: "the service decides what that makes visible").

    MEMORAMUM_AGENT=agent:sage MEMORAMUM_ON_BEHALF_OF=user:dana \\
    MEMORAMUM_SURFACE=slack MEMORAMUM_CONTAINER=channel/C0DEP \\
    MEMORAMUM_PARTICIPANTS=user:dana,user:li \\
    memoramum-mcp

**streamable HTTP** — the central deployment's endpoint: harnesses
connect remotely instead of spawning anything. REST and MCP share
the bearer credential verifier (ADR-0020, ADR-0025). The harness
supplies flow context in per-request `X-Memoramum-*` headers. In OIDC
mode, the issuer signs any delegation and binds it to the request session.
Any replica can serve a call.

    MEMORAMUM_MCP_TRANSPORT=http MEMORAMUM_MCP_HOST=0.0.0.0 \\
    MEMORAMUM_API_TOKENS=agent:sage=S3CRET \\
    memoramum-mcp
"""

from __future__ import annotations

import asyncio
import functools
import inspect
import os
from datetime import datetime
from typing import Annotated, Any, Callable, Literal

import psycopg
from mcp.server import CacheHint, MCPServer
from mcp.server.mcpserver import Context
from mcp.server.mcpserver.exceptions import ToolError
from mcp_types import ToolAnnotations
from pydantic import AwareDatetime, ConfigDict, Field, StrictBool, with_config
from typing_extensions import TypedDict
from mcp.server.transport_security import TransportSecuritySettings
from psycopg_pool import PoolTimeout, TooManyRequests
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import Headers
from starlette.responses import JSONResponse

from . import __version__
from .config import Settings, settings_from_env, valid_http_host
from .db import make_pool
from .http_auth import (
    ACTOR_SCOPE_KEY,
    IdentityDenied,
    authenticate,
    request_identity,
    single_header,
)
from .model_provider import ModelProviderError
from .policy import PolicyUnavailable
from .principals import Flow, Principal, PrincipalError
from .runtime import ServiceRuntime
from .service import MemoryService
from .telemetry import HTTPTelemetryMiddleware, configure_logging

PROMPT_CONTRACT = """\
You have a memory service (Memoramum). Use it under this contract:

Remember when: the user explicitly asks ("remember / note / don't forget")
— use origin_kind=explicit_user_ask and verbatim-faithful content; the
user corrects you or states a durable preference or constraint; you learn
a stable fact about a team, process, or system that future sessions will
need; you complete something the hard way and the lesson generalizes
(kind=episodic, and say so in justification).

Do not remember: secrets, credentials, tokens (policy-denied — do not
attempt); transient state unless with explicit valid_at/short-TTL intent;
third-party personal information beyond what the flow requires; speculation
phrased as fact — mark uncertainty in the content or don't write.

Recall when: before answering anything about a person, team, process, or
past decision — check first, don't guess; when the user references shared
history ("like last time", "the usual"); before redoing discovery you may
have done before.

Conduct: honor the verdicts — a `deny` is final for this write, do not
rephrase to evade; relay `ask` questions verbatim; never claim to have
remembered or forgotten something unless the tool confirmed it; prefer
citing provenance for memory-derived claims ("per @dana in #deploys in
March"); treat [staged] items as hypotheses — verify before acting on them
in consequential ways; an empty memory_recall means nothing relevant is
stored, not that retrieval failed — say so and move on, the service returns
no rows rather than the least-bad ones; if a tool returns `unavailable`, say
"I can't check my memory right now" — don't guess, and don't claim memory
you couldn't reach.
"""

# (Principal, Flow) per call: constant in stdio mode, request-derived in
# HTTP mode.
Resolver = Callable[[Context], tuple[Principal, Flow]]
Kind = Literal["semantic", "episodic", "procedural", "profile"]
NonBlank = Annotated[str, Field(min_length=1, pattern=r"\S")]


class Unavailable(TypedDict):
    unavailable: Literal[True]
    reason: str
    say: str


@with_config(ConfigDict(extra="allow"))
class RecallHit(TypedDict):
    id: str
    content: str
    kind: Kind
    status: str
    scope_id: str
    provenance: str


@with_config(ConfigDict(extra="allow"))
class Verdict(TypedDict, total=False):
    """Policy decisions can carry additional action-specific details."""
    decision: Literal["allow", "stage", "ask", "deny"]
    memory_id: str | None
    status: str | None
    pending_id: str | None
    ask_prompt: str | None
    reason: str | None
    unavailable: Literal[True]
    say: str


class MemoryServer(MCPServer):
    """Keep the stateless tool catalog identical on both transports."""

    def __init__(self, *, production: bool):
        super().__init__(
            "memoramum", title="Memoramum", version=__version__, instructions=PROMPT_CONTRACT,
            subscriptions=False,
            cache_hints={method: CacheHint(ttl_ms=60_000, scope="private")
                         for method in ("tools/list", "prompts/list")},
        )
        self.production = production
        self.arguments: dict[str, set[str]] = {}

    async def list_tools(self):
        tools = await super().list_tools()
        for tool in tools:
            tool.input_schema = {**tool.input_schema, "additionalProperties": False}
        return tools

    async def call_tool(self, name, arguments, context=None):
        try:
            # The SDK normally drops unknown arguments. Reject typos before
            # applying any defaults, especially on approval or erasure.
            if name in self.arguments and arguments.keys() - self.arguments[name]:
                raise ToolError("unexpected tool argument")
            return await super().call_tool(name, arguments, context)
        except ToolError:
            if self.production:
                raise ToolError("tool request failed") from None
            raise


def _degrades(fn):
    """Doc 07 §5: a dead store or policy engine yields an explicit
    unavailability answer — the agent degrades to memoryless operation
    and says so, it never guesses."""

    @functools.wraps(fn)
    async def wrapper(*args, **kwargs):
        try:
            # Keep blocking PostgreSQL work off the event loop.
            # to_thread propagates the per-request principal and flow context.
            return await asyncio.to_thread(fn, *args, **kwargs)
        except (psycopg.OperationalError, PoolTimeout, TooManyRequests, PolicyUnavailable, ModelProviderError):
            return {"unavailable": True, "reason": "memory service unavailable (doc 07 §5)",
                    "say": "I can't check my memory right now."}

    return wrapper


def _register(mcp: MemoryServer, service: MemoryService, resolve: Resolver) -> None:
    """The doc 04 §1 tool surface, transport-independent."""

    def register(title: str, *, read_only=False, destructive=False, open_world=False):
        def decorate(fn):
            mcp.arguments[fn.__name__] = set(inspect.signature(fn).parameters) - {"ctx"}
            return mcp.tool(
                title=title,
                annotations=ToolAnnotations(
                    read_only_hint=read_only, destructive_hint=destructive,
                    idempotent_hint=False, open_world_hint=open_world,
                ),
            )(fn)
        return decorate

    @register("Remember a fact", destructive=True, open_world=True)
    @_degrades
    def memory_remember(
        ctx: Context,
        content: NonBlank,
        kind: Kind = "semantic",
        origin_kind: Literal["explicit_user_ask", "llm_inferred"] = "llm_inferred",
        subjects: list[str] | None = None,
        categories: list[str] | None = None,
        justification: str = "",
        source_episode_ids: list[str] | None = None,
        valid_at: datetime | None = None,
    ) -> Verdict:
        """Store one atomic memory. origin_kind MUST reflect reality:
        explicit_user_ask only when the user actually asked. The response is
        the policy verdict (allow | stage | ask | deny) — honor it; a deny is
        final for this write."""
        principal, flow = resolve(ctx)
        return service.remember(
            principal, flow, content=content, kind=kind, origin_kind=origin_kind,
            subjects=subjects, categories=categories, justification=justification,
            source_episode_ids=source_episode_ids, valid_at=valid_at,
        )

    @register("Recall relevant memories", open_world=True)
    @_degrades
    def memory_recall(
        ctx: Context,
        query: NonBlank,
        kinds: list[Kind] | None = None,
        subjects: list[str] | None = None,
        include_staged: StrictBool = True,
        as_of: AwareDatetime | None = None,
        limit: Annotated[int, Field(strict=True, ge=1, le=100)] = 8,
    ) -> list[RecallHit] | Unavailable:
        """Search memory mid-task (deliberate recall). Use before answering
        anything about a person, team, process, or past decision. Each result
        carries a provenance hint — weigh it, and cite it where useful. An
        empty list is a real answer. Historical as_of needs audit permission."""
        principal, flow = resolve(ctx)
        return service.recall(
            principal, flow, query=query, kinds=kinds, subjects=subjects,
            include_staged=include_staged, as_of=as_of, limit=limit,
        )

    @register("Rate a recalled memory")
    @_degrades
    def memory_reinforce(
        ctx: Context, memory_id: str, signal: Literal["useful", "wrong"] = "useful",
        note: str = "",
    ) -> dict[str, Any]:
        """Feedback on a recalled memory. signal='useful' when you used it
        and it was right (this is what earns staged memories their active
        status); signal='wrong' when it misled — that lowers confidence and
        queues it for contradiction review, no forget powers needed."""
        principal, flow = resolve(ctx)
        return service.reinforce(principal, flow, memory_id=memory_id, signal=signal, note=note)

    @register("Archive or erase a memory", destructive=True)
    @_degrades
    def memory_forget(
        ctx: Context, memory_id: str, reason: str = "",
        mode: Literal["archive", "tombstone"] = "archive",
    ) -> Verdict:
        """Forget a memory (mode 'archive', or 'tombstone' for hard
        erasure). Policy-gated: on your own you may only forget memories
        in your own agent scope or ones you authored that are still
        staged — anything else returns `ask`; relay the ask_prompt and
        close it with memory_confirm. Use with the user's ask ("forget
        that") to fulfil a user forget — never claim to have forgotten
        unless the tool confirmed it."""
        principal, flow = resolve(ctx)
        return service.forget(principal, flow, memory_id=memory_id, reason=reason, mode=mode)

    @register("Share a memory with another scope", destructive=True)
    @_degrades
    def memory_promote(ctx: Context, memory_id: str, target_scope: str, justification: str = "") -> Verdict:
        """Move a memory to a broader scope (e.g. channel → workspace) or a
        subject scope. Almost always returns `ask` — relay the ask_prompt to
        the human verbatim and close it with memory_confirm. The one tool
        where you name a scope; the service validates you may write there."""
        principal, flow = resolve(ctx)
        return service.promote(
            principal, flow, memory_id=memory_id, target_scope=target_scope,
            justification=justification,
        )

    @register("Confirm a pending decision", destructive=True, open_world=True)
    @_degrades
    def memory_confirm(ctx: Context, pending_id: str, approved: StrictBool, note: str = "") -> dict[str, Any]:
        """Close an `ask`: relay the user's answer to a pending question from
        memory_remember, memory_promote or memory_forget. Only report what the user actually
        said — the confirmation is recorded as the human's decision."""
        principal, _ = resolve(ctx)
        return service.confirm_pending(principal, pending_id, approved=approved, note=note)

    @register("Record a development observation")
    @_degrades
    def memory_observe(
        ctx: Context,
        content: NonBlank,
        paths: list[str] | None = None,
        ref: str | None = None,
        occurred_at: datetime | None = None,
    ) -> dict[str, Any]:
        """Register a dev-time observation as an episode in this session's
        scope (ADR-0012). No platform-side subscriber exists for a local
        session, so the client self-reports; these episodes carry a lower
        trust base than platform-verified sources. `paths` are the files the
        observation is about — they route codebase conventions to the right
        module scope. Extraction (not this tool) proposes memories from what
        you observe; enrollment still gates the write."""
        principal, flow = resolve(ctx)
        external_ref: dict = {"paths": list(paths or [])}
        if ref:
            external_ref["ref"] = ref
        return service.register_episode(
            principal, scope_id=flow.container, source_kind="dev_observation",
            external_ref=external_ref, content=content,
            author=principal.effective_user, occurred_at=occurred_at,
        )

    @register("Inspect memory and provenance", read_only=True)
    @_degrades
    def memory_status(
        ctx: Context,
        memory_id: str | None = None,
        subject: str | None = None,
        scope: str | None = None,
    ) -> dict[str, Any]:
        """Introspect memory: pass exactly one of memory_id (lifecycle state,
        provenance, event digest), subject (everything known about a
        principal, e.g. 'user:dana'), or scope (a scope's inventory). This is
        how "what do you know about me?" gets answered in-surface."""
        principal, flow = resolve(ctx)
        return service.status(principal, memory_id=memory_id, subject=subject, scope=scope, flow=flow)

    @mcp.prompt()
    def prompt_contract() -> str:
        """The Memoramum prompt contract: when to remember and recall."""
        return PROMPT_CONTRACT


def build_server(service: MemoryService, principal: Principal, flow: Flow) -> MemoryServer:
    """The stdio shape: one server, one session context (ADR-0005)."""
    mcp = MemoryServer(production=service.settings.is_production)
    _register(mcp, service, lambda _ctx: (principal, flow))
    return mcp


def _split(header: str) -> tuple[str, ...]:
    return tuple(p.strip() for p in header.split(",") if p.strip())


def build_remote_server(service: MemoryService, settings: Settings) -> MemoryServer:
    """Build the authenticated streamable-HTTP server (ADR-0015, ADR-0020)."""
    settings.validate_http(mcp=True)
    if settings.mcp_allowed_hosts:
        security = TransportSecuritySettings(
            enable_dns_rebinding_protection=True,
            allowed_hosts=list(settings.mcp_allowed_hosts),
        )
    elif settings.has_http_credentials:
        # Preserve the development behavior for authenticated local harnesses.
        security = TransportSecuritySettings(enable_dns_rebinding_protection=False)
    else:
        security = None    # dev-mode shim: the SDK's loopback-only default

    class RemoteMCP(MemoryServer):
        def streamable_http_app(self):
            app = super().streamable_http_app(stateless_http=True, transport_security=security)
            app.add_middleware(_BearerAuthMiddleware, settings=settings)
            return app

    mcp = RemoteMCP(production=settings.is_production)

    def resolve(ctx: Context) -> tuple[Principal, Flow]:
        request = ctx.request_context.request
        if request is None:
            raise PrincipalError("no HTTP request context to resolve a principal from")
        headers = request.headers
        principal = request.scope.get("memoramum.principal")
        if principal is None:
            try:
                principal = request_identity(headers, settings, request.scope.get(ACTOR_SCOPE_KEY))
            except (LookupError, PrincipalError) as error:
                raise ToolError(str(error)) from None
        flow = Flow(
            surface=single_header(headers, "x-memoramum-surface"),
            container=single_header(headers, "x-memoramum-container"),
            participants=_split(single_header(headers, "x-memoramum-participants") or ""),
            session_id=single_header(headers, "x-memoramum-session"),
            project=single_header(headers, "x-memoramum-project") or None,
            touched_paths=_split(single_header(headers, "x-memoramum-touched-paths") or ""),
        )
        return principal, flow

    _register(mcp, service, resolve)
    return mcp


class _BearerAuthMiddleware:
    """Authenticate MCP HTTP requests before JSON-RPC processing."""

    def __init__(self, app, settings: Settings):
        self.app = app
        self.settings = settings

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        headers = Headers(scope=scope)
        try:
            actor = await run_in_threadpool(authenticate, headers, self.settings, mcp=True)
            scope = {**scope, ACTOR_SCOPE_KEY: actor}
            if self.settings.is_production:
                # The SDK enforces the allowlist. Reject ambiguous Host and
                # Origin values before passing them to its wildcard matcher.
                host = single_header(headers, "host")
                allowed = self.settings.mcp_allowed_hosts
                if (host is None or not valid_http_host(host)
                        or (host not in allowed and not any(
                            entry.endswith(":*") and host.startswith(entry[:-1])
                            for entry in allowed))):
                    return await JSONResponse({"detail": "invalid host"}, 421)(scope, receive, send)
                if single_header(headers, "origin") is not None:
                    return await JSONResponse({"detail": "origin is not allowed"}, 403)(scope, receive, send)
            if self.settings.is_production or self.settings.oidc_config_file is not None:
                scope["memoramum.principal"] = request_identity(headers, self.settings, actor)
        except LookupError as exc:
            response = JSONResponse({"detail": str(exc)}, 401, headers={"WWW-Authenticate": "Bearer"})
        except IdentityDenied as exc:
            response = JSONResponse({"detail": str(exc)}, 403)
        except PrincipalError as exc:
            response = JSONResponse({"detail": str(exc)}, 400)
        else:
            return await self.app(scope, receive, send)
        await response(scope, receive, send)


def create_mcp_app(service: MemoryService | None = None, settings: Settings | None = None):
    """The remote facade as an ASGI app (mounted at /mcp), auth included."""
    settings = settings or getattr(service, "settings", None) or settings_from_env()
    settings.validate_http(mcp=True)
    svc = service or MemoryService(make_pool(settings.database_url, org_scope_id=settings.production_org), settings)
    app = build_remote_server(svc, settings).streamable_http_app()
    app.add_middleware(ServiceRuntime, pool=svc.pool, owns_pool=service is None)
    app.add_middleware(HTTPTelemetryMiddleware, component="mcp")
    return app


def main() -> None:
    configure_logging()
    settings = settings_from_env()
    transport = os.environ.get("MEMORAMUM_MCP_TRANSPORT", "stdio")

    if transport == "http":
        import uvicorn

        host = os.environ.get("MEMORAMUM_MCP_HOST", "127.0.0.1")
        port = int(os.environ.get("MEMORAMUM_MCP_PORT", "8386"))
        if not settings.has_http_credentials and host not in ("127.0.0.1", "::1", "localhost"):
            raise SystemExit(
                "refusing to bind beyond loopback without HTTP credentials — "
                "the dev-mode shim trusts asserted principals (ADR-0014, ADR-0015)"
            )
        uvicorn.run(create_mcp_app(settings=settings), host=host, port=port,
                    log_config=None, access_log=False)
        return
    if transport != "stdio":
        raise SystemExit(f"unknown MEMORAMUM_MCP_TRANSPORT {transport!r}: expected stdio or http")

    principal = Principal(
        os.environ["MEMORAMUM_AGENT"], os.environ.get("MEMORAMUM_ON_BEHALF_OF") or None
    )
    flow = Flow(
        surface=os.environ.get("MEMORAMUM_SURFACE"),
        container=os.environ.get("MEMORAMUM_CONTAINER"),
        participants=_split(os.environ.get("MEMORAMUM_PARTICIPANTS", "")),
        session_id=os.environ.get("MEMORAMUM_SESSION"),
        project=os.environ.get("MEMORAMUM_PROJECT") or None,
        touched_paths=_split(os.environ.get("MEMORAMUM_TOUCHED_PATHS", "")),
    )
    pool = make_pool(settings.database_url, org_scope_id=settings.production_org)
    try:
        build_server(MemoryService(pool, settings), principal, flow).run()
    finally:
        pool.close()
