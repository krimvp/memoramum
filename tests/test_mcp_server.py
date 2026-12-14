"""All eight memory tools and the prompt contract on the stdio transport."""

import sys

import pytest
from conftest import DEPLOYS_FLOW, SAGE_FOR_DANA, TEST_DB
from mcp import Client, StdioServerParameters

from memoramum.mcp_server import build_server


@pytest.fixture(scope="module")
def server(svc):
    return build_server(svc, SAGE_FOR_DANA, DEPLOYS_FLOW)


async def test_tool_surface(server):
    tools = {t.name for t in await server.list_tools()}
    assert tools == {"memory_remember", "memory_recall", "memory_reinforce",
                     "memory_forget", "memory_status", "memory_promote",
                     "memory_confirm", "memory_observe"}
    prompts = {p.name for p in await server.list_prompts()}
    assert "prompt_contract" in prompts


async def test_remember_then_recall_via_tools(server):
    result = await server.call_tool("memory_remember", {
        "content": "The staging environment is refreshed every Monday morning",
        "kind": "semantic",
        "origin_kind": "explicit_user_ask",
        "justification": "dana asked to keep this",
    })
    verdict = result.structured_content
    assert verdict["decision"] == "allow" and verdict["status"] == "active"

    result = await server.call_tool("memory_recall", {"query": "staging environment refresh"})
    contents = result.structured_content["result"]
    assert any(m["id"] == verdict["memory_id"] for m in contents)


@pytest.mark.parametrize(("mode", "version"), [("auto", "2026-07-28"), ("legacy", "2025-11-25")])
async def test_stdio_subprocess_negotiation_and_tool_use(svc, mode, version):
    params = StdioServerParameters(
        command=sys.executable,
        args=["-c", "from memoramum.mcp_server import main; main()"],
        env={
            "MEMORAMUM_DATABASE_URL": TEST_DB,
            "MEMORAMUM_AGENT": "agent:sage",
            "MEMORAMUM_ON_BEHALF_OF": "user:dana",
            "MEMORAMUM_SURFACE": "slack",
            "MEMORAMUM_CONTAINER": "channel/C0DEP",
        },
    )
    async with Client(params, mode=mode, read_timeout_seconds=10) as client:
        assert client.protocol_version == version
        assert client.server_info.name == "memoramum" and client.server_info.version
        assert len((await client.list_tools()).tools) == 8
        prompt = await client.get_prompt("prompt_contract")
        assert "Remember when" in prompt.messages[0].content.text
        result = await client.call_tool("memory_recall", {"query": "qzxunseenstdio"})
        assert not result.is_error and result.structured_content == {"result": []}
