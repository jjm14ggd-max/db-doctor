"""Interoperability: the official ``mcp`` Python SDK client drives our server.

db-doctor implements the MCP stdio transport itself, without the SDK, to keep
its zero-dependency promise. That claim is only worth something if a real client
accepts the server, so this test boots ``db-doctor-mcp`` through
``mcp.client.stdio`` and talks to it with ``mcp.ClientSession``: initialize,
tools/list, tools/call, and a refusal.

Skipped when the SDK is not installed (``pip install '.[sdk-test]'``).
"""

from __future__ import annotations

import asyncio
import os
import sys
from pathlib import Path

import pytest

mcp = pytest.importorskip("mcp")
from mcp import ClientSession  # noqa: E402
from mcp.client.stdio import StdioServerParameters, stdio_client  # noqa: E402

pytestmark = pytest.mark.integration

DSN = os.environ.get("DB_DOCTOR_TEST_DSN", "")
ROOT = Path(__file__).resolve().parents[2]


async def _drive(dsn: str) -> dict:
    params = StdioServerParameters(
        command=sys.executable,
        args=["-m", "db_doctor.mcp", "--dsn", dsn, "--log-level", "ERROR"],
        env={**os.environ, "PYTHONPATH": str(ROOT)},
        cwd=str(ROOT),
    )
    async with stdio_client(params) as (read, write):
        async with ClientSession(read, write) as session:
            init = await session.initialize()
            tools = await session.list_tools()
            health = await session.call_tool("diagnose_health", {"checks": ["locks", "cache"]})
            refused = await session.call_tool("explain_slow_query", {"sql": "DROP TABLE orders"})
            return {
                "init": init,
                "tools": tools,
                "health": health,
                "refused": refused,
            }


@pytest.mark.integration
def test_official_sdk_client_accepts_the_server() -> None:
    if not DSN:
        pytest.skip("set DB_DOCTOR_TEST_DSN to run the MCP integration tests")

    outcome = asyncio.run(asyncio.wait_for(_drive(DSN), timeout=120))

    init = outcome["init"]
    assert init.server_info.name == "db-doctor-mcp"
    assert init.protocol_version

    names = {tool.name for tool in outcome["tools"].tools}
    assert {"diagnose_health", "explain_slow_query", "analyze_lock_tree",
            "generate_rca_draft"} <= names
    diagnose = next(tool for tool in outcome["tools"].tools if tool.name == "diagnose_health")
    assert diagnose.input_schema["type"] == "object"
    assert diagnose.annotations.read_only_hint is True

    health = outcome["health"]
    assert health.is_error is False
    assert health.structured_content["engine"] == "postgres"
    assert "db-doctor report" in health.content[0].text

    refused = outcome["refused"]
    assert refused.is_error is True
    assert refused.structured_content["rule"] == "not_read"
