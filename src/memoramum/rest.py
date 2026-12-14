"""REST facade (doc 04 §5): platform code, review UIs, admin, audit.

Bearer credentials bind requests to principals. Hosted HTTP supports
static credentials (ADR-0020) or issuer-signed access tokens (ADR-0025).
"""

from __future__ import annotations

import os
from datetime import datetime
from typing import Any

import psycopg
from fastapi import APIRouter, Depends, FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute
from fastapi.security import HTTPBearer
from psycopg_pool import PoolTimeout, TooManyRequests
from starlette.concurrency import run_in_threadpool
from pydantic import BaseModel, ConfigDict, Field

from .config import Settings, settings_from_env
from .db import make_pool
from .http_auth import ACTOR_SCOPE_KEY, IdentityDenied, authenticate, request_identity
from .model_provider import ModelProviderError
from .policy import PolicyUnavailable
from .principals import Flow, Principal, PrincipalError
from .runtime import ServiceRuntime
from .service import AccessDenied, MemoryService, NotFound
from .telemetry import HTTPTelemetryMiddleware, configure_logging

MAX_BODY_BYTES = 4 * 1024 * 1024


def _bounded_request(request: Request) -> Request:
    """Bound streamed and fixed-length REST bodies after credential verification."""
    received = 0

    async def receive():
        nonlocal received
        message = await request.receive()
        received += len(message.get("body", b""))
        if received > MAX_BODY_BYTES:
            raise HTTPException(413, "request body too large")
        return message

    return Request(request.scope, receive=receive)


class FlowBody(BaseModel):
    surface: str | None = None
    container: str | None = None
    participants: list[str] = Field(default_factory=list)
    session_id: str | None = None
    project: str | None = None
    touched_paths: list[str] = Field(default_factory=list)

    def to_flow(self) -> Flow:
        return Flow(self.surface, self.container, tuple(self.participants), self.session_id,
                    self.project, tuple(self.touched_paths))


class PrincipalBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    agent: str
    on_behalf_of: str | None = None


class ContextBlockRequest(BaseModel):
    principal: PrincipalBody | None = None
    flow: FlowBody
    focus: str | None = None
    token_budget: int = Field(default=1200, ge=1, le=32768)


class EpisodeRequest(BaseModel):
    scope_id: str
    source_kind: str
    external_ref: dict[str, Any]
    content: str | None = None
    author: str | None = None
    occurred_at: datetime | None = None


class MembershipSyncRequest(BaseModel):
    surface: str                        # heartbeat after each sync cycle (doc 07 §5)


class ScopeRequest(BaseModel):
    id: str
    family: str
    parent_scope_id: str | None = None
    surface: str | None = None
    external_ref: dict[str, Any] | None = None
    trust_class: str = "internal_public"


class RelationRequest(BaseModel):
    relation: str
    principal: str
    remove: bool = False


class ModulePathsRequest(BaseModel):
    module_scope_id: str
    globs: list[str] = Field(default_factory=list)   # replace semantics (ADR-0010)


class ReviewRequest(BaseModel):
    action: str                    # confirm | reject
    note: str = ""


class ResolutionRequest(BaseModel):
    resolution: str                # supersede | keep_both | reject
    invalid_at: datetime | None = None
    note: str = ""


class PendingResolutionRequest(BaseModel):
    approved: bool
    note: str = ""


class PolicyRequest(BaseModel):
    document: dict[str, Any] | str      # a policy document, or its YAML text (doc 05 §5)


class SimulationRequest(BaseModel):
    document: dict[str, Any] | str
    days: int = Field(default=30, ge=1, le=3650)


class ForgetRequest(BaseModel):
    reason: str = ""
    mode: str = "archive"               # archive | tombstone (doc 03 §6)


class ErasureRequest(BaseModel):
    subject: str                        # 'user:dana'
    legal_basis: str = "gdpr_art_17"
    note: str = ""


class QuarantineRequest(BaseModel):
    """The source predicate of doc 06 §3: episode source, author, agent,
    time window — any combination, at least one."""

    episode_id: str | None = None
    author: str | None = None
    source_kind: str | None = None
    agent: str | None = None
    scope_id: str | None = None
    occurred_from: datetime | None = None
    occurred_to: datetime | None = None
    note: str = ""


class QuarantineResolution(BaseModel):
    memory_id: str
    action: str                         # restore | tombstone
    note: str = ""


class FreezeRequest(BaseModel):
    frozen: bool
    reason: str = ""


def create_app(service: MemoryService | None = None, settings: Settings | None = None) -> FastAPI:
    settings = settings or getattr(service, "settings", None) or settings_from_env()
    settings.validate_http()
    svc = service or MemoryService(make_pool(settings.database_url, org_scope_id=settings.production_org), settings)
    app = FastAPI(title="memoramum", version="0.1.0",
                  openapi_url=None if settings.is_production else "/openapi.json")

    app.add_middleware(ServiceRuntime, pool=svc.pool, owns_pool=service is None)
    app.add_middleware(HTTPTelemetryMiddleware, component="rest")

    class AuthenticatedRoute(APIRoute):
        def get_route_handler(self):
            downstream = super().get_route_handler()

            async def handle(request: Request):
                try:
                    request.scope[ACTOR_SCOPE_KEY] = await run_in_threadpool(
                        authenticate, request.headers, settings
                    )
                except LookupError as exc:
                    raise HTTPException(401, str(exc), headers={"WWW-Authenticate": "Bearer"}) from None
                return await downstream(_bounded_request(request))

            return handle

    # Verify credentials before reading request bodies. The dependency
    # describes the bearer credential in the development OpenAPI schema.
    api = APIRouter(route_class=AuthenticatedRoute,
                    dependencies=[Depends(HTTPBearer(auto_error=False))] if settings.has_http_credentials else [])

    def request_principal(
        request: Request, body_principal: PrincipalBody | None = None,
        body_flow: FlowBody | None = None,
    ) -> Principal:
        try:
            return request_identity(
                request.headers, settings, request.scope[ACTOR_SCOPE_KEY],
                body_actor=body_principal.agent if body_principal is not None else None,
                body_user=body_principal.on_behalf_of if body_principal is not None else None,
                body_user_supplied=(body_principal is not None
                                    and "on_behalf_of" in body_principal.model_fields_set),
                body_session=body_flow.session_id if body_flow is not None else None,
                has_body_flow=body_flow is not None,
            )
        except IdentityDenied as exc:
            raise HTTPException(403, str(exc)) from None
        except PrincipalError as exc:
            raise HTTPException(400, str(exc)) from None
        except LookupError as exc:
            raise HTTPException(401, str(exc), headers={"WWW-Authenticate": "Bearer"}) from None

    def header_principal(request: Request) -> Principal:
        return request_principal(request)

    @app.exception_handler(AccessDenied)
    async def _denied(request: Request, exc: AccessDenied):
        detail = "access denied" if settings.is_production else str(exc)
        return JSONResponse({"detail": detail}, status_code=403)

    @app.exception_handler(NotFound)
    async def _missing(request: Request, exc: NotFound):
        detail = "resource not found" if settings.is_production else str(exc)
        return JSONResponse({"detail": detail}, status_code=404)

    @app.exception_handler(ValueError)
    async def _bad(request: Request, exc: ValueError):
        detail = "invalid request" if settings.is_production else str(exc)
        return JSONResponse({"detail": detail}, status_code=400)

    @app.exception_handler(RequestValidationError)
    async def _validation_error(request: Request, exc: RequestValidationError):
        return JSONResponse({"detail": "request validation failed"}, status_code=422)

    @app.exception_handler(psycopg.IntegrityError)
    async def _conflict(request: Request, exc: psycopg.IntegrityError):
        return JSONResponse({"detail": "data constraint violated"}, status_code=409)

    @app.exception_handler(Exception)
    async def _unexpected(request: Request, exc: Exception):
        # Starlette's server-error handler wraps user middleware. Preserve
        # correlation even for an unexpected failure generated outside it.
        return JSONResponse({"detail": "internal service error"}, status_code=500,
                            headers={"X-Request-ID": request.state.request_id})

    @app.exception_handler(psycopg.DataError)
    async def _invalid_data(request: Request, exc: psycopg.DataError):
        return JSONResponse({"detail": "invalid request data"}, status_code=400)

    # Doc 07 §5: fail closed, and say so. A dead policy engine refuses
    # writes (queue and retry); a dead store degrades surfaces to
    # memoryless operation — the context block is optional enrichment.
    @app.exception_handler(ModelProviderError)
    @app.exception_handler(PolicyUnavailable)
    @app.exception_handler(PoolTimeout)
    @app.exception_handler(TooManyRequests)
    @app.exception_handler(psycopg.OperationalError)
    async def _unavailable(request: Request, exc: Exception):
        return JSONResponse(
            {"detail": "memory service unavailable (doc 07 §5)"},
            status_code=503, headers={"Retry-After": "30"},
        )

    @app.get("/healthz")
    def healthz():
        return {"ok": True, "phase": "P5"}

    @api.post("/v1/context-block")
    def context_block(body: ContextBlockRequest, request: Request):
        principal = request_principal(request, body.principal, body.flow)
        return svc.context_block(
            principal, body.flow.to_flow(), focus=body.focus, token_budget=body.token_budget
        )

    @api.post("/v1/episodes")
    def register_episode(body: EpisodeRequest, principal: Principal = Depends(header_principal)):
        return svc.register_episode(
            principal, scope_id=body.scope_id, source_kind=body.source_kind,
            external_ref=body.external_ref, content=body.content, author=body.author,
            occurred_at=body.occurred_at,
        )

    @api.post("/v1/membership-sync")
    def membership_sync(body: MembershipSyncRequest,
                        principal: Principal = Depends(header_principal)):
        return svc.record_membership_sync(principal, surface=body.surface)

    @api.get("/v1/memories/{memory_id}")
    def get_memory(memory_id: str, principal: Principal = Depends(header_principal)):
        return svc.get_memory(principal, memory_id)

    @api.get("/v1/memories/{memory_id}/history")
    def memory_history(memory_id: str, principal: Principal = Depends(header_principal)):
        return svc.memory_history(principal, memory_id)

    @api.get("/v1/subjects/{subject}/memories")
    def subject_memories(subject: str, principal: Principal = Depends(header_principal)):
        return svc.subject_memories(principal, subject)

    @api.get("/v1/scopes/{scope_id:path}/memories")
    def scope_memories(scope_id: str, principal: Principal = Depends(header_principal)):
        return svc.scope_memories(principal, scope_id)

    @api.get("/v1/audit/events")
    def audit_events(
        action: str | None = None, actor: str | None = None,
        memory_id: str | None = None, scope_id: str | None = None, limit: int = 100,
        principal: Principal = Depends(header_principal),
    ):
        return svc.audit_events(
            principal, action=action, actor=actor, memory_id=memory_id,
            scope_id=scope_id, limit=limit,
        )

    @api.get("/v1/metrics")
    def metrics(days: int = 30, principal: Principal = Depends(header_principal)):
        if not 1 <= days <= 3650:
            raise HTTPException(400, "days must be between 1 and 3650")
        return svc.metrics(principal, days=days)

    @api.get("/v1/episodes/{episode_id}")
    def get_episode(episode_id: str, principal: Principal = Depends(header_principal)):
        return svc.get_episode(principal, episode_id)

    # --- scope tree & enrollment admin ---

    @api.post("/v1/scopes")
    def create_scope(body: ScopeRequest, principal: Principal = Depends(header_principal)):
        return svc.create_scope(
            principal, scope_id=body.id, family=body.family,
            parent_scope_id=body.parent_scope_id, surface=body.surface,
            external_ref=body.external_ref, trust_class=body.trust_class,
        )

    @api.post("/v1/scopes/{scope_id:path}/relations")
    def set_relation(scope_id: str, body: RelationRequest,
                     principal: Principal = Depends(header_principal)):
        svc.set_relation(principal, scope_id, body.relation, body.principal, remove=body.remove)
        return {"ok": True}

    # The ADR-0010 module-boundary mapping: repository path globs → module
    # scope (org-admin/system; replace semantics).
    @api.post("/v1/module-paths")
    def set_module_paths(body: ModulePathsRequest,
                         principal: Principal = Depends(header_principal)):
        return svc.set_module_paths(
            principal, module_scope_id=body.module_scope_id, globs=body.globs
        )

    # --- review surface: staged triage & held contradictions (doc 07 §6 P2) ---

    @api.get("/v1/review/staged")
    def staged_queue(scope_id: str | None = None,
                     principal: Principal = Depends(header_principal)):
        return svc.staged_queue(principal, scope_id=scope_id)

    @api.post("/v1/memories/{memory_id}/review")
    def review_memory(memory_id: str, body: ReviewRequest,
                      principal: Principal = Depends(header_principal)):
        return svc.review_staged(principal, memory_id, action=body.action, note=body.note)

    @api.get("/v1/review/contradictions")
    def contradiction_queue(include_resolved: bool = False,
                            principal: Principal = Depends(header_principal)):
        return svc.contradictions(principal, include_resolved=include_resolved)

    # --- ask confirmations (doc 04 §1, doc 06 §1.2) ---

    @api.get("/v1/review/pending")
    def pending_queue(scope_id: str | None = None,
                      principal: Principal = Depends(header_principal)):
        return svc.pending_queue(principal, scope_id=scope_id)

    @api.post("/v1/review/pending/{pending_id}")
    def resolve_pending(pending_id: str, body: PendingResolutionRequest,
                        principal: Principal = Depends(header_principal)):
        return svc.confirm_pending(principal, pending_id, approved=body.approved,
                                   note=body.note)

    # --- policy administration (doc 05 §5) ---

    @api.get("/v1/policies")
    def list_policies(principal: Principal = Depends(header_principal)):
        return svc.policies(principal)

    @api.post("/v1/policies")
    def put_policy(body: PolicyRequest, principal: Principal = Depends(header_principal)):
        return svc.put_policy(principal, body.document)

    @api.post("/v1/policies/simulate")
    def simulate_policy(body: SimulationRequest,
                        principal: Principal = Depends(header_principal)):
        return svc.simulate_policy(principal, body.document, days=body.days)

    @api.post("/v1/review/contradictions/{queue_id}")
    def resolve_contradiction(queue_id: str, body: ResolutionRequest,
                              principal: Principal = Depends(header_principal)):
        return svc.resolve_contradiction(
            principal, queue_id, resolution=body.resolution,
            invalid_at=body.invalid_at, note=body.note,
        )

    # --- forgetting & incident response (doc 03 §6, doc 06 §2–3) ---

    @api.post("/v1/memories/{memory_id}/forget")
    def forget_memory(memory_id: str, body: ForgetRequest,
                      principal: Principal = Depends(header_principal)):
        return svc.forget(principal, Flow(), memory_id=memory_id,
                          reason=body.reason, mode=body.mode)

    @api.post("/v1/erasure-requests")
    def request_erasure(body: ErasureRequest,
                        principal: Principal = Depends(header_principal)):
        return svc.request_erasure(principal, subject=body.subject,
                                   legal_basis=body.legal_basis, note=body.note)

    @api.get("/v1/erasure-requests/{request_id}")
    def erasure_request(request_id: str,
                        principal: Principal = Depends(header_principal)):
        return svc.erasure_request(principal, request_id)

    @api.post("/v1/quarantine")
    def quarantine(body: QuarantineRequest,
                   principal: Principal = Depends(header_principal)):
        return svc.quarantine(
            principal, episode_id=body.episode_id, author=body.author,
            source_kind=body.source_kind, agent=body.agent, scope_id=body.scope_id,
            occurred_from=body.occurred_from, occurred_to=body.occurred_to, note=body.note,
        )

    @api.get("/v1/quarantine")
    def quarantine_queue(include_resolved: bool = False,
                         principal: Principal = Depends(header_principal)):
        return svc.quarantine_queue(principal, include_resolved=include_resolved)

    @api.post("/v1/quarantine/{request_id}")
    def resolve_quarantine(request_id: str, body: QuarantineResolution,
                           principal: Principal = Depends(header_principal)):
        return svc.resolve_quarantine(principal, request_id, body.memory_id,
                                      action=body.action, note=body.note)

    @api.post("/v1/agents/{agent}/freeze")
    def freeze_agent(agent: str, body: FreezeRequest,
                     principal: Principal = Depends(header_principal)):
        return svc.set_agent_freeze(principal, agent, frozen=body.frozen,
                                    reason=body.reason)

    app.include_router(api)
    return app


def main() -> None:
    import uvicorn

    configure_logging()
    settings = settings_from_env()
    host = os.environ.get("MEMORAMUM_API_HOST", "127.0.0.1")
    port = int(os.environ.get("MEMORAMUM_API_PORT", "8385"))
    if not settings.has_http_credentials and host not in ("127.0.0.1", "::1", "localhost"):
        raise SystemExit(
            "refusing to bind beyond loopback without HTTP credentials — "
            "the dev-mode shim trusts asserted principals (ADR-0014)"
        )
    uvicorn.run(create_app(settings=settings), host=host, port=port,
                log_config=None, access_log=False)
