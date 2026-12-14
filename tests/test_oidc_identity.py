"""Issuer-signed credentials through both HTTP facades."""

import json
from time import time

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi.testclient import TestClient

from memoramum.config import Settings
from memoramum.mcp_server import create_mcp_app
from memoramum.rest import create_app

ISSUER = "https://issuer.example.test"
AUDIENCE = "memoramum"


class IdentityService:
    pool = None

    def metrics(self, principal, **kwargs):
        return {"actor": principal.actor, "user": principal.on_behalf_of}

    def context_block(self, principal, flow, **kwargs):
        return {**self.metrics(principal), "session": flow.session_id}


def public_jwk(key, kid):
    return {**jwt.algorithms.RSAAlgorithm.to_jwk(key.public_key(), as_dict=True), "kid": kid}


@pytest.fixture
def oidc(tmp_path):
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    path = tmp_path / "identity.json"
    document = {
        "issuer": ISSUER,
        "audience": AUDIENCE,
        "principal_claim": "identity_id",
        "principals": {"sage": "agent:sage"},
        "service_principals": {"ingest": "system:ingest"},
        "jwks": {"keys": [public_jwk(key, "current")]},
    }
    path.write_text(json.dumps(document))
    settings = Settings(
        oidc_config_file=str(path), api_tokens=(),
        delegations=frozenset({("agent:sage", "user:dana")}),
    )
    return settings, path, document, key


def authorization(key, *, kid="current", typ="at+jwt", **overrides):
    now = int(time())
    claims = {
        "iss": ISSUER, "aud": AUDIENCE, "sub": "issuer-subject", "identity_id": "sage",
        "iat": now, "exp": now + 60, "jti": "token-id", **overrides,
    }
    token = jwt.encode(claims, key, algorithm="RS256", headers={"kid": kid, "typ": typ})
    return {"authorization": f"Bearer {token}"}


def test_rest_verifies_signature_and_claims(oidc):
    settings, _, _, key = oidc
    client = TestClient(create_app(IdentityService(), settings))
    other_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    for headers in [
        {}, authorization(other_key), authorization(key, kid="unknown"),
        authorization(key, typ="JWT"), authorization(key, aud="another-resource"),
        authorization(key, exp=1), authorization(key, iss="https://other.example.test"),
        authorization(key, identity_id="agent:sage"), authorization(key, nbf=int(time()) + 600),
        authorization(key, sub="ingest", iat=int(time()) - 1000),
        authorization(key, identity_id="ingest"),
        authorization(key, iat=int(time()) - 3600),
    ]:
        response = client.get("/v1/metrics", headers=headers)
        assert response.status_code == 401
        assert response.headers["www-authenticate"] == "Bearer"
    assert client.get("/v1/metrics", headers=authorization(key)).json()["actor"] == "agent:sage"
    service = client.get("/v1/metrics", headers=authorization(key, sub="ingest"))
    assert service.json()["actor"] == "system:ingest"


def test_rest_delegation_requires_issuer_grant_and_matching_session(oidc):
    settings, _, _, key = oidc
    client = TestClient(create_app(IdentityService(), settings))
    details = {"memoramum_on_behalf_of": "user:dana", "memoramum_session": "thread-7"}
    headers = authorization(key, **details)
    assert client.get("/v1/metrics", headers=headers).status_code == 403
    response = client.post(
        "/v1/context-block", headers=headers,
        json={"flow": {"session_id": "thread-7"}},
    )
    assert response.json() == {"actor": "agent:sage", "user": "user:dana", "session": "thread-7"}
    assert client.post("/v1/context-block", headers=headers,
                       json={"flow": {"session_id": "thread-8"}}).status_code == 403
    assert client.get("/v1/metrics", headers={
        **authorization(key), "x-memoramum-on-behalf-of": "user:dana",
    }).status_code == 403
    denied = authorization(key, **{**details, "memoramum_on_behalf_of": "user:someone-else"})
    assert client.get("/v1/metrics", headers={
        **denied, "x-memoramum-session": "thread-7",
    }).status_code == 403


def test_mcp_checks_delegation_and_live_revocation_and_rotation(oidc):
    settings, path, document, key = oidc
    request = {"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}}
    common = {"accept": "application/json, text/event-stream", "mcp-protocol-version": "2025-06-18"}
    app = create_mcp_app(IdentityService(), settings)
    with TestClient(app) as client:
        delegated = authorization(
            key, memoramum_on_behalf_of="user:dana", memoramum_session="thread-7",
        )
        assert client.post("/mcp", headers={**common, **delegated}, json=request).status_code == 403
        headers = {**common, **delegated, "x-memoramum-session": "thread-7"}
        assert client.post("/mcp", headers=headers, json=request).status_code == 200
        document["revoked_jtis"] = ["token-id"]
        path.write_text(json.dumps(document))
        assert client.post("/mcp", headers=headers, json=request).status_code == 401

        replacement = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        document["jwks"]["keys"] = [public_jwk(replacement, "next")]
        path.write_text(json.dumps(document))
        former = {**common, **authorization(key, jti="unrevoked")}
        current = {**common, **authorization(replacement, kid="next", jti="unrevoked")}
        assert client.post("/mcp", headers=former, json=request).status_code == 401
        assert client.post("/mcp", headers=current, json=request).status_code == 200
        path.unlink()
        assert client.post("/mcp", headers=current, json=request).status_code == 401
