"""Identity resolution shared by REST and MCP over HTTP (ADR-0020, ADR-0025)."""

from __future__ import annotations

import jwt
from starlette.datastructures import Headers

from .config import Settings, resolve_bearer_actor
from .identity import IdentityConfig, VerifiedAccessToken
from .principals import Principal, PrincipalError, validate_http_principal


ACTOR_SCOPE_KEY = "memoramum.actor"


class IdentityDenied(PrincipalError):
    pass


def authenticate(
    headers: Headers, settings: Settings, *, mcp: bool = False,
) -> str | VerifiedAccessToken | None:
    values = headers.getlist("authorization")
    if len(values) > 1:
        raise LookupError("valid bearer token required")
    authorization = next(iter(values), None)
    if settings.oidc_config_file is None:
        return resolve_bearer_actor(settings.api_tokens, authorization)
    scheme, _, token = (authorization or "").partition(" ")
    if scheme.lower() != "bearer" or not token or any(ch.isspace() for ch in token):
        raise LookupError("valid bearer token required")
    try:
        credential = IdentityConfig.load(settings.oidc_config_file).verify(token)
    except (ValueError, KeyError, TypeError, OverflowError, RecursionError, jwt.PyJWTError):
        raise LookupError("valid bearer token required") from None
    if mcp and not credential.actor.startswith("agent:"):
        raise LookupError("valid bearer token required")
    return credential


def single_header(headers: Headers, name: str) -> str | None:
    values = headers.getlist(name)
    if len(values) > 1:
        raise PrincipalError(f"duplicate {name} header")
    return next(iter(values), None)


def request_identity(
    headers: Headers,
    settings: Settings,
    credential: str | VerifiedAccessToken | None,
    *,
    body_actor: str | None = None,
    body_user: str | None = None,
    body_user_supplied: bool = False,
    body_session: str | None = None,
    has_body_flow: bool = False,
) -> Principal:
    token = credential if isinstance(credential, VerifiedAccessToken) else None
    token_actor = token.actor if token else credential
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
        if settings.has_http_credentials or settings.is_production:
            raise LookupError("valid bearer token required")
        raise LookupError("no principal: dev mode requires X-Memoramum-Actor or a body principal")

    user = body_user if body_user_supplied else header_user
    if token is not None:
        if ((header_user is not None or body_user_supplied) and user != token.user):
            raise IdentityDenied("asserted delegation does not match the token")
        if token.user is not None:
            header_session = single_header(headers, "x-memoramum-session")
            session = body_session if has_body_flow else header_session
            if session != token.session or header_session not in (None, token.session):
                raise IdentityDenied("request session does not match the delegation")
            if (actor, token.user) not in settings.delegations:
                raise IdentityDenied("delegation is not allowed for this actor")
        return Principal(actor, token.user)

    if user is not None:
        validate_http_principal(user)
        if (settings.is_production or settings.delegations) and (actor, user) not in settings.delegations:
            raise IdentityDenied("delegation is not allowed for this actor")
    return Principal(actor, user)
