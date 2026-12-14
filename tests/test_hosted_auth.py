"""Hosted identity and secret handling without a running database."""

from dataclasses import replace

import pytest
from fastapi.testclient import TestClient
from psycopg_pool import PoolTimeout

from memoramum.config import Settings, parse_api_tokens, parse_delegations
from memoramum.mcp_server import build_remote_server, create_mcp_app
from memoramum.rest import create_app

DATABASE_URL = "postgresql://store-user:store-password@postgres/memoramum"
TOKEN = "fixture-SgH2-xPp36Hq-64KsUWQw-FHc8848"
KEY = "fixture-zmeDrPg91riM5-TJ4bz1OF5Jl62i6"
SAGE = "agent:sage"
DANA = "user:dana"
AUTHORIZATION = {"authorization": f"Bearer {TOKEN}"}
BODY = {"flow": {"surface": "slack", "container": "channel/C0DEP"}}
MCP_HEADERS = {
    **AUTHORIZATION,
    "accept": "application/json, text/event-stream",
    "mcp-protocol-version": "2025-06-18",
}
MCP_LIST = {"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}}


class StandInService:
    pool = None

    def context_block(self, principal, flow, **kwargs):
        return {"actor": principal.actor, "user": principal.on_behalf_of}

    def metrics(self, principal, **kwargs):
        return {"actor": principal.actor, "user": principal.on_behalf_of}

    def recall(self, principal, flow, **kwargs):
        raise ValueError("private failure detail")


@pytest.fixture
def production(monkeypatch):
    monkeypatch.delenv("MEMORAMUM_EXTRACTOR", raising=False)
    return Settings(
        environment="production",
        database_url=DATABASE_URL,
        api_tokens=((SAGE, TOKEN),),
        attestation_key=KEY,
        mcp_allowed_hosts=("mcp.example.test", "mcp.example.test:*"),
        delegations=parse_delegations("agent:sage=user:dana,agent:sage=user:li"),
    )


def test_http_factories_validate_before_opening_a_pool(production):
    for factory in (create_app, create_mcp_app):
        with pytest.raises(ValueError, match="requires MEMORAMUM_API_TOKENS"):
            factory(settings=replace(production, api_tokens=()))
    with pytest.raises(ValueError, match="requires MEMORAMUM_MCP_ALLOWED_HOSTS"):
        create_mcp_app(settings=replace(production, mcp_allowed_hosts=()))


@pytest.mark.parametrize("overrides, setting", [
    ({"environment": "staging"}, "MEMORAMUM_ENV"),
    ({"database_url": ""}, "MEMORAMUM_DATABASE_URL"),
    ({"database_url": "malformed-private-connection-string"}, "MEMORAMUM_DATABASE_URL"),
    ({"api_tokens": ((SAGE, "weak"),)}, "API tokens"),
    ({"attestation_key": "dev-attestation-key"}, "MEMORAMUM_ATTESTATION_KEY"),
    ({"attestation_key": TOKEN}, "attestation key"),
    ({"mcp_allowed_hosts": ("*",)}, "MEMORAMUM_MCP_ALLOWED_HOSTS"),
    ({"embedder": "hash"}, "MEMORAMUM_EMBEDDER"),
    ({"judge": "overlap"}, "MEMORAMUM_JUDGE"),
    ({"pii_analyzer": "none"}, "MEMORAMUM_PII"),
    ({"extractor": "marker"}, "MEMORAMUM_EXTRACTOR"),
    ({"reflector": "theme"}, "MEMORAMUM_REFLECTOR"),
])
def test_invalid_production_settings_are_rejected(production, overrides, setting):
    with pytest.raises(ValueError, match=setting) as exc:
        replace(production, **overrides)
    assert "malformed-private-connection-string" not in str(exc.value)
    assert TOKEN not in str(exc.value)


def test_secret_files(production, tmp_path, monkeypatch):
    monkeypatch.setenv("MEMORAMUM_ENV", "production")
    for name, value in {
        "DATABASE_URL": DATABASE_URL,
        "API_TOKENS": f"{SAGE}={TOKEN}",
        "ATTESTATION_KEY": KEY,
    }.items():
        env = f"MEMORAMUM_{name}"
        path = tmp_path / name
        path.write_text(value + "\n")
        monkeypatch.delenv(env, raising=False)
        monkeypatch.setenv(f"{env}_FILE", str(path))

    settings = Settings()
    assert settings.database_url == DATABASE_URL
    assert settings.api_tokens == ((SAGE, TOKEN),)
    assert settings.attestation_key == KEY
    assert settings.extractor == "none"
    assert not any(secret in repr(settings) for secret in (DATABASE_URL, TOKEN, KEY))

    monkeypatch.setenv("MEMORAMUM_API_TOKENS", f"{SAGE}={TOKEN}")
    with pytest.raises(ValueError, match="set only one of MEMORAMUM_API_TOKENS"):
        Settings()


def test_invalid_token_specs_do_not_disclose_values():
    for spec in (TOKEN, f"{TOKEN}=other", f"agent:sage={TOKEN},user:dana={TOKEN}"):
        with pytest.raises(ValueError, match="MEMORAMUM_API_TOKENS") as exc:
            parse_api_tokens(spec)
        assert TOKEN not in str(exc.value)
    with pytest.raises(ValueError, match="exact principals"):
        parse_delegations("agent:sage=user:*")


def test_rest_authenticates_before_parsing_the_body(production):
    client = TestClient(create_app(service=StandInService(), settings=production))
    for headers in (
        [],
        [("authorization", f"Bearer {TOKEN}"), ("authorization", f"Bearer {TOKEN}")],
        [(b"authorization", b"Bearer \xff")],
    ):
        response = client.post("/v1/context-block", content="{private", headers=headers)
        assert response.status_code == 401
        assert response.headers["www-authenticate"] == "Bearer"
        assert "private" not in response.text


def test_rest_identity_checks_header_and_body_assertions(production):
    client = TestClient(create_app(service=StandInService(), settings=production))
    for principal, assertions in (
        ({"agent": SAGE}, {"x-memoramum-actor": "user:root"}),
        ({"agent": "user:root"}, {"x-memoramum-actor": SAGE}),
        ({"agent": SAGE, "on_behalf_of": DANA}, {"x-memoramum-on-behalf-of": "user:li"}),
        ({"agent": SAGE, "on_behalf_of": None}, {"x-memoramum-on-behalf-of": DANA}),
        ({"agent": SAGE, "on_behalf_of": "user:root"}, {}),
    ):
        response = client.post("/v1/context-block", headers={**AUTHORIZATION, **assertions},
                               json={**BODY, "principal": principal})
        assert response.status_code == 403
        assert "user:root" not in response.text

    response = client.post("/v1/context-block", headers=AUTHORIZATION,
                           json={**BODY, "principal": {"agent": SAGE, "on_behalf_of": DANA}})
    assert response.status_code == 200 and response.json() == {"actor": SAGE, "user": DANA}

    response = client.post("/v1/context-block", headers=AUTHORIZATION,
                           json={**BODY, "principal": {"agent": {"private": TOKEN}}})
    assert response.status_code == 422 and TOKEN not in response.text
    assert client.get("/openapi.json").status_code == 404
    assert client.get("/docs").status_code == 404


def test_rest_delegation_fails_closed_and_pool_timeouts_are_generic(production, monkeypatch):
    service = StandInService()
    client = TestClient(create_app(service=service, settings=replace(production, delegations=frozenset())))
    delegated = {**AUTHORIZATION, "x-memoramum-on-behalf-of": DANA}
    assert client.get("/v1/metrics", headers=delegated).status_code == 403
    assert client.get("/v1/metrics", headers=AUTHORIZATION).json() == {"actor": SAGE, "user": None}
    repeated = [*AUTHORIZATION.items(), ("x-memoramum-actor", SAGE), ("x-memoramum-actor", SAGE)]
    assert client.get("/v1/metrics", headers=repeated).status_code == 400

    def pool_timeout(*args, **kwargs):
        raise PoolTimeout(DATABASE_URL)

    monkeypatch.setattr(service, "metrics", pool_timeout)
    response = client.get("/v1/metrics", headers=AUTHORIZATION)
    assert response.status_code == 503 and response.headers["retry-after"] == "30"
    assert DATABASE_URL not in response.text


def test_mcp_requires_host_and_auth_on_the_low_level_factory(production):
    service = StandInService()
    app = build_remote_server(service, production).streamable_http_app()
    with TestClient(app, base_url="http://mcp.example.test:8386") as client:
        missing = client.post("/mcp", json=MCP_LIST)
        repeated = [*MCP_HEADERS.items(), *AUTHORIZATION.items()]
        assert missing.status_code == 401
        assert client.post("/mcp", headers=repeated, json=MCP_LIST).status_code == 401
        assert client.post("/mcp", headers={**MCP_HEADERS, "host": "other.example.test"},
                           json=MCP_LIST).status_code == 421
        assert client.post("/mcp", headers={**MCP_HEADERS, "host": "mcp.example.test:5,other"},
                           json=MCP_LIST).status_code == 421
        assert client.post("/mcp", headers=MCP_HEADERS, json=MCP_LIST).status_code == 200


def test_mcp_production_delegation_and_tool_errors(production):
    app = create_mcp_app(service=StandInService(), settings=production)
    with TestClient(app, base_url="http://mcp.example.test") as client:
        allowed = {**MCP_HEADERS, "x-memoramum-on-behalf-of": DANA}
        denied = {**MCP_HEADERS, "x-memoramum-on-behalf-of": "user:root"}
        assert client.post("/mcp", headers=allowed, json=MCP_LIST).status_code == 200
        assert client.post("/mcp", headers=denied, json=MCP_LIST).status_code == 403
        body = {**MCP_LIST, "method": "tools/call",
                "params": {"name": "memory_recall", "arguments": {"query": "anything"}}}
        response = client.post("/mcp", headers=allowed, json=body)
        assert response.status_code == 200 and "tool request failed" in response.text
        assert "private failure detail" not in response.text
