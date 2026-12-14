"""Verification of issuer-signed OAuth access tokens (ADR-0025)."""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

import jwt
from cryptography.hazmat.primitives.asymmetric.rsa import RSAPublicKey

from .principals import validate_http_principal


ALGORITHM = "RS256"
MAX_CONFIG_BYTES = 1024 * 1024
MAX_TOKEN_BYTES = 16 * 1024
ACCESS_TOKEN_MAX_SECONDS = 3600
SERVICE_TOKEN_MAX_SECONDS = 300
USER_CLAIM = "memoramum_on_behalf_of"
SESSION_CLAIM = "memoramum_session"


@dataclass(frozen=True)
class VerifiedAccessToken:
    actor: str
    user: str | None
    session: str | None


def _identifier(value: object) -> str:
    if not isinstance(value, str) or not value or not value.isprintable():
        raise ValueError("invalid identity identifier")
    return value


def _unique_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate identity configuration field")
        result[key] = value
    return result


@dataclass(frozen=True)
class IdentityConfig:
    issuer: str
    audience: str
    principal_claim: str
    principals: dict[str, str]
    service_principals: dict[str, str]
    keys: dict[str, RSAPublicKey]
    revoked_jtis: frozenset[str]

    @classmethod
    def load(cls, filename: str) -> IdentityConfig:
        try:
            with Path(filename).open("rb") as stream:
                raw = stream.read(MAX_CONFIG_BYTES + 1)
            if len(raw) > MAX_CONFIG_BYTES:
                raise ValueError("identity configuration too large")
            data = json.loads(raw, object_pairs_hook=_unique_object)
            issuer = _identifier(data["issuer"])
            url = urlsplit(issuer)
            if (url.scheme != "https" or not url.hostname or url.username is not None
                    or url.query or url.fragment):
                raise ValueError("identity issuer requires an HTTPS issuer URL")
            audience = _identifier(data["audience"])
            claim = _identifier(data.get("principal_claim", "sub"))
            principals = {
                _identifier(value): validate_http_principal(principal)
                for value, principal in data["principals"].items()
            }
            services = {
                _identifier(value): validate_http_principal(principal)
                for value, principal in data.get("service_principals", {}).items()
            }
            if (not (principals or services) or principals.keys() & services.keys()
                    or any(not value.startswith("system:") for value in services.values())
                    or any(value.startswith("system:") for value in principals.values())):
                raise ValueError("ambiguous or invalid identity mapping")

            keys = {}
            for entry in data["jwks"]["keys"]:
                kid = _identifier(entry["kid"])
                if (kid in keys or entry["kty"] != "RSA" or entry.get("alg", ALGORITHM) != ALGORITHM
                        or entry.get("use", "sig") != "sig"
                        or entry.get("key_ops", ["verify"]) != ["verify"]
                        or set(entry) & {"d", "p", "q", "dp", "dq", "qi", "oth"}):
                    raise ValueError("invalid signing key")
                key = jwt.PyJWK.from_dict(entry, algorithm=ALGORITHM).key
                if not isinstance(key, RSAPublicKey) or key.key_size < 2048:
                    raise ValueError("invalid signing key")
                keys[kid] = key
            revoked = data.get("revoked_jtis", [])
            if not keys or not isinstance(revoked, list):
                raise ValueError("invalid signing keys or revocations")
            return cls(issuer, audience, claim, principals, services, keys,
                       frozenset(_identifier(jti) for jti in revoked))
        except (OSError, ValueError, TypeError, KeyError, AttributeError,
                OverflowError, RecursionError, jwt.PyJWTError):
            raise ValueError("invalid MEMORAMUM_OIDC_CONFIG_FILE") from None

    def verify(self, token: str) -> VerifiedAccessToken:
        if len(token) > MAX_TOKEN_BYTES:
            raise ValueError("access token too large")
        header = jwt.get_unverified_header(token)
        if (header.get("typ") not in ("at+jwt", "application/at+jwt")
                or header.get("alg") != ALGORITHM
                or any(name in header for name in ("crit", "jku", "jwk", "x5u", "x5c"))):
            raise ValueError("invalid access token header")
        key = self.keys[_identifier(header.get("kid"))]
        claims = jwt.decode(
            token, key=key, algorithms=[ALGORITHM], issuer=self.issuer, audience=self.audience,
            options={"require": ["iss", "aud", "sub", "exp", "iat", "jti"], "strict_aud": True},
        )
        subject = _identifier(claims["sub"])
        expires, issued = claims["exp"], claims["iat"]
        if (type(expires) is not int or type(issued) is not int or expires <= issued
                or expires - issued > ACCESS_TOKEN_MAX_SECONDS
                or ("nbf" in claims and type(claims["nbf"]) is not int)
                or _identifier(claims["jti"]) in self.revoked_jtis):
            raise ValueError("invalid access token validity")

        if subject in self.service_principals:
            if expires - issued > SERVICE_TOKEN_MAX_SECONDS or USER_CLAIM in claims or SESSION_CLAIM in claims:
                raise ValueError("invalid service access token")
            return VerifiedAccessToken(self.service_principals[subject], None, None)

        actor = self.principals[_identifier(claims.get(self.principal_claim))]
        if USER_CLAIM not in claims and SESSION_CLAIM not in claims:
            return VerifiedAccessToken(actor, None, None)
        user = validate_http_principal(claims.get(USER_CLAIM))
        session = _identifier(claims.get(SESSION_CLAIM))
        if (not actor.startswith("agent:") or not user.startswith("user:")
                or any(ch.isspace() or ch == "," for ch in session)):
            raise ValueError("invalid delegation claims")
        return VerifiedAccessToken(actor, user, session)
