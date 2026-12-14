"""Check the local deployment's probes and authenticated REST and MCP routes."""

import json
import os
import urllib.error
import urllib.request
from pathlib import Path

root = Path(__file__).resolve().parents[1]


def read_token(name: str) -> str:
    tokens = (root / ".local-secrets" / name).read_text(encoding="utf-8").strip()
    return tokens.split(",", maxsplit=1)[0].partition("=")[2].strip()


api_token = read_token("api-tokens")
mcp_token = read_token("mcp-tokens")
api = f"http://127.0.0.1:{os.getenv('MEMORAMUM_API_PORT', '8385')}"
mcp = f"http://127.0.0.1:{os.getenv('MEMORAMUM_MCP_PORT', '8386')}"


def request(
    url: str, expected: int, payload: dict | None = None, token: str | None = None,
    *, extra_headers: dict[str, str] | None = None,
) -> tuple[str, bytes]:
    headers = {"Accept": "application/json, text/event-stream", **(extra_headers or {})}
    data = None
    if payload is not None:
        headers["Content-Type"] = "application/json"
        data = json.dumps(payload).encode()
    if token:
        headers["Authorization"] = f"Bearer {token}"
    try:
        response = urllib.request.urlopen(urllib.request.Request(url, data, headers), timeout=5)
    except urllib.error.HTTPError as error:
        response = error
    with response:
        if response.status != expected:
            raise SystemExit(f"{url} returned HTTP {response.status}, expected {expected}")
        return response.headers.get_content_type(), response.read()


for facade in (api, mcp):
    for probe in ("/livez", "/readyz"):
        request(facade + probe, 200)

request(api + "/v1/metrics", 401)
request(api + "/v1/metrics", 401, token=mcp_token)
request(api + "/v1/context-block", 200, {"flow": {}}, token=api_token)
# An authenticated, incomplete request reaches validation without changing data.
request(api + "/v1/scopes", 422, {}, token=api_token)
initialize = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "initialize",
    "params": {
        "protocolVersion": "2025-03-26",
        "capabilities": {},
        "clientInfo": {"name": "local-smoke", "version": "1.0"},
    },
}
request(mcp + "/mcp", 401, initialize)
request(mcp + "/mcp", 401, initialize, token=api_token)
content_type, body = request(mcp + "/mcp", 200, initialize, token=mcp_token)
if content_type == "text/event-stream":
    body = next(line.removeprefix(b"data: ") for line in body.splitlines() if line.startswith(b"data: "))
reply = json.loads(body)
if reply.get("result", {}).get("serverInfo", {}).get("name") != "memoramum":
    raise SystemExit("MCP initialize did not return Memoramum server information")
# Modern clients start with discovery, without initialize or any affinity.
modern = "2026-07-28"
for method in ("server/discover", "tools/list"):
    message = {
        "jsonrpc": "2.0", "id": 2, "method": method,
        "params": {"_meta": {
            "io.modelcontextprotocol/protocolVersion": modern,
            "io.modelcontextprotocol/clientInfo": {"name": "local-smoke", "version": "1.0"},
            "io.modelcontextprotocol/clientCapabilities": {},
        }},
    }
    _, body = request(
        mcp + "/mcp", 200, message, token=mcp_token,
        extra_headers={"MCP-Protocol-Version": modern, "MCP-Method": method},
    )
    result = json.loads(body)["result"]
    if method == "server/discover" and modern not in result["supportedVersions"]:
        raise SystemExit("MCP discovery omitted the expected protocol revision")
    if method == "tools/list" and len(result["tools"]) != 8:
        raise SystemExit("MCP tool catalog incomplete")
print("REST and MCP probes, authentication, initialization and discovery passed.")
