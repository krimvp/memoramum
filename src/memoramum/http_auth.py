"""Identity resolution shared by REST and MCP over HTTP (ADR-0020)."""

from __future__ import annotations

from starlette.datastructures import Headers

from .config import Settings, resolve_bearer_actor
from .principals import Principal, PrincipalError, validate_http_principal


ACTOR_SCOPE_KEY = "memoramum.actor"


class IdentityDenied(PrincipalError):
    pass


def authenticate(headers: Headers, settings: Settings) -> str | None:
    values = headers.getlist("authorization")
    if len(values) > 1:
        raise LookupError("valid bearer token required")
    return resolve_bearer_actor(settings.api_tokens, next(iter(values), None))


def single_header(headers: Headers, name: str) -> str | None:
    values = headers.getlist(name)
    if len(values) > 1:
        raise PrincipalError(f"duplicate {name} header")
    return next(iter(values), None)


def request_identity(
    headers: Headers,
    settings: Settings,
    token_actor: str | None,
    *,
    body_actor: str | None = None,
    body_user: str | None = None,
    body_user_supplied: bool = False,
) -> Principal:
    header_actor = single_header(headers, "x-memoramum-actor")
    header_user = single_header(headers, "x-memoramum-on-behalf-of")
    for assertion in (header_actor, body_actor):
        if assertion is None:
            continue
        if token_actor is not None and assertion != token_actor:
            raise IdentityDenied("asserted actor does not match the token's principal")
        validate_http_principal(assertion)

    if header_actor is not None and body_actor is not None and header_actor != body_actor:
        raise IdentityDenied("actor assertions disagree")
    if header_user is not None and body_user_supplied and header_user != body_user:
        raise IdentityDenied("delegation assertions disagree")

    actor = token_actor or header_actor or body_actor
    if actor is None:
        if settings.api_tokens or settings.is_production:
            raise LookupError("valid bearer token required")
        raise LookupError("no principal: dev mode requires X-Memoramum-Actor or a body principal")

    user = body_user if body_user_supplied else header_user
    if user is not None:
        validate_http_principal(user)
        if (settings.is_production or settings.delegations) and (actor, user) not in settings.delegations:
            raise IdentityDenied("delegation is not allowed for this actor")
    return Principal(actor, user)
