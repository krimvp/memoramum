"""Model provider contracts over real local HTTP and PostgreSQL."""

import json
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread

import pytest

from conftest import SAGE_FOR_DANA, SYSTEM, TEST_DB
from memoramum.config import Settings
from memoramum.consolidator import Consolidator
from memoramum.embedding import DIM, make_embedder
from memoramum.extraction import ExtractionWorker
from memoramum.model_provider import ModelProviderError
from memoramum.principals import Flow
from memoramum.service import MemoryService


@pytest.fixture
def endpoint(monkeypatch, tmp_path):
    state = {"calls": [], "invalid": False}

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            state["calls"].append((self.path, request, self.headers.get("Authorization")))
            if state.get("redirect"):
                self.send_response(307)
                self.send_header("Location", "/unexpected")
                self.end_headers()
                return
            if self.path == "/v1/embeddings":
                vector = [1.0] + [0.0] * (DIM - 1)
                if state["invalid"]:
                    vector[0] = True
                response = {"data": [{"index": 0, "embedding": vector}]}
            elif self.path == "/v1/chat/completions":
                texts = json.loads(request["messages"][1]["content"])
                evidence = [{"source": int(i), "quote": text} for i, text in texts.items()]
                candidates = []
                if list(texts.values()) == ["Blue release manifests need two approvals."]:
                    candidates = [{"kind": "semantic", "content": texts["0"],
                                   "evidence": evidence}]
                elif len(texts) >= 3 and all("amethyst" in text for text in texts.values()):
                    candidates = [{"kind": "semantic", "content": "Review amethyst rollbacks.",
                                   "evidence": evidence}]
                if state["invalid"] and candidates:
                    candidates[0]["evidence"][0]["source"] = 9999
                response = {"choices": [{"finish_reason": "stop", "message": {
                    "content": json.dumps({"candidates": candidates})
                }}]}
            else:
                self.send_error(404)
                return
            body = json.dumps(response).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as httpd:
        token = tmp_path / "key"
        token.write_text("test-key\n", encoding="utf-8")
        for purpose in ("EMBEDDING", "EXTRACTION", "REFLECTION"):
            prefix = f"MEMORAMUM_{purpose}"
            monkeypatch.setenv(prefix + "_BASE_URL", f"http://127.0.0.1:{httpd.server_port}/v1")
            monkeypatch.setenv(prefix + "_MODEL", "offline-model")
            monkeypatch.setenv(prefix + "_API_KEY_FILE", str(token))
        thread = Thread(target=httpd.serve_forever)
        thread.start()
        try:
            yield state
        finally:
            httpd.shutdown()
            thread.join()


def test_embedding_rejects_boolean_values_and_secret_conflicts(endpoint, monkeypatch):
    embedder = make_embedder("openai")
    assert embedder.embed("text") == [1.0] + [0.0] * (DIM - 1)
    endpoint["invalid"] = True
    with pytest.raises(ModelProviderError, match="invalid embedding"):
        embedder.embed("text")
    endpoint["redirect"] = True
    with pytest.raises(ModelProviderError, match="request failed"):
        embedder.embed("text")
    assert [path for path, _, _ in endpoint["calls"]] == ["/v1/embeddings"] * 3

    monkeypatch.setenv("MEMORAMUM_EMBEDDING_API_KEY", "conflict")
    with pytest.raises(ValueError, match="set only one"):
        make_embedder("openai")


def test_model_providers_use_policy_and_persist_provenance(endpoint, svc, pool):
    scope = "channel/MODELTEST"
    svc.create_scope(SYSTEM, scope_id=scope, family="container",
                     parent_scope_id="workspace/T024B", surface="slack")
    svc.set_relation(SYSTEM, scope, "member", "user:dana")
    svc.set_relation(SYSTEM, scope, "writer_agent", "agent:sage")
    svc.set_relation(SYSTEM, scope, "reader_agent", "agent:sage")
    models = MemoryService(pool, Settings(database_url=TEST_DB, embedder="openai",
                                          extractor="openai", reflector="openai"))
    flow = Flow(surface="slack", container=scope, session_id="model-test")
    now = datetime.now(timezone.utc)
    ep = models.register_episode(
        SYSTEM, scope_id=scope, source_kind="slack_message", external_ref={"ts": "model-test"},
        author="user:dana", content="Blue release manifests need two approvals.",
        occurred_at=now - timedelta(hours=1),
    )
    worker = ExtractionWorker(models)
    endpoint["invalid"] = True
    with pytest.raises(ModelProviderError, match="ungrounded"):
        worker.run(now, only_scopes=[scope])
    assert scope in {row["scope_id"] for row in worker.due_scopes(now)}
    endpoint["invalid"] = False
    extracted, = worker.run(now, only_scopes=[scope])[scope]["proposed"]
    assert extracted["decision"] == "stage"
    assert worker.run(now, only_scopes=[scope]) == {}
    status = models.status(SYSTEM, memory_id=extracted["memory_id"])
    assert status["provenance"]["origin_kind"] == "agent_observed"
    assert {(s["source_type"], s["source_id"]) for s in status["sources"]} == {
        ("episode", str(ep["id"]))
    }
    recalled = models.recall(SAGE_FOR_DANA, flow, query="deployment")
    assert extracted["memory_id"] in {row["id"] for row in recalled}

    mids = {models.remember(
        SAGE_FOR_DANA, flow, content=text, kind="episodic",
        origin_kind="explicit_user_ask", categories=["rollback"],
    )["memory_id"] for text in (
        "Late amethyst rollback lacked a reviewer.",
        "The amethyst rollback review caught a missing index.",
        "An amethyst rollback reviewer found a failing health check.",
    )}
    expired = models.remember(
        SAGE_FOR_DANA, flow, content="Expired information about releases.", kind="episodic",
        origin_kind="explicit_user_ask",
    )["memory_id"]
    with pool.connection() as conn:
        conn.execute("UPDATE memories SET expires_at=now() WHERE id=%s", (expired,))
    endpoint["invalid"] = True
    with pytest.raises(ModelProviderError, match="ungrounded"):
        Consolidator(models).reflect(now)
    with pool.connection() as conn:
        assert not conn.execute("SELECT FROM reflection_state WHERE scope_id=%s", (scope,)).fetchone()
    endpoint["invalid"] = False
    reflected, = [item for item in Consolidator(models).reflect(now) if item["scope_id"] == scope]
    assert reflected["decision"] == "allow"
    calls = len(endpoint["calls"])
    assert Consolidator(models).reflect(now) == []
    assert len(endpoint["calls"]) == calls
    models.remember(SAGE_FOR_DANA, flow, content="New amethyst release evidence.",
                    kind="episodic", origin_kind="explicit_user_ask")
    calls = len(endpoint["calls"])
    Consolidator(models).reflect(now)
    assert len(endpoint["calls"]) > calls
    status = models.status(SYSTEM, memory_id=reflected["memory_id"])
    assert status["provenance"]["origin_kind"] == "consolidated"
    assert status["memory"]["categories"] == ["rollback"]
    assert {s["source_id"] for s in status["sources"] if s["source_type"] == "memory"} == mids
    assert all(auth == "Bearer test-key" for _, _, auth in endpoint["calls"])


def test_extraction_screens_legacy_rows_before_model_call(endpoint, svc, pool, monkeypatch):
    scope = "channel/MODELPRIVACY"
    svc.create_scope(SYSTEM, scope_id=scope, family="container",
                     parent_scope_id="workspace/T024B", surface="slack")
    svc.set_relation(SYSTEM, scope, "writer_agent", "agent:sage")
    now = datetime.now(timezone.utc)
    ids = [
        svc.register_episode(
            SYSTEM, scope_id=scope, source_kind="slack_message", external_ref={},
            content=text, occurred_at=now - timedelta(days=2),
        )["id"]
        for text in ("BSN: 123.456.782", "past the retention deadline", "deploy complete")
    ]
    with pool.connection() as conn:
        conn.execute("UPDATE episodes SET recorded_at=now()-interval '2 days' WHERE id=%s", (ids[1],))
    monkeypatch.setenv("MEMORAMUM_RAW_EPISODE_RETENTION_DAYS", "1")
    settings = Settings(database_url=TEST_DB, environment="production",
                        attestation_key="a" * 48, extractor="openai")
    worker = ExtractionWorker(MemoryService(pool, settings))
    worker.run(now, only_scopes=[scope])
    worker.run(now, only_scopes=[scope])
    (path, body, _), = endpoint["calls"]
    assert path == "/v1/chat/completions"
    assert json.loads(body["messages"][1]["content"]) == {"0": "deploy complete"}
