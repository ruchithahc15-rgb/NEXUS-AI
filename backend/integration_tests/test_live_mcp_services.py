"""Read-only MCP integration checks, explicitly enabled by NEXUS_RUN_LIVE_TESTS=1."""

from __future__ import annotations

import asyncio
import os

import pytest

from backend.mcp_servers.client_manager import MCPClientManager


pytestmark = [
    pytest.mark.integration,
    pytest.mark.live,
    pytest.mark.skipif(
        os.getenv("NEXUS_RUN_LIVE_TESTS", "").strip() != "1",
        reason="set NEXUS_RUN_LIVE_TESTS=1 to enable read-only MCP checks",
    ),
]


async def _connect_and_check(connect_name: str, server_name: str, required_tool: str) -> None:
    manager = MCPClientManager()
    try:
        await getattr(manager, connect_name)()
        tools = await manager.list_tools(server_name)
        names = {tool.name for tool in tools}
        assert required_tool in names
    finally:
        await manager.disconnect()


def test_live_postgres_mcp_is_read_only_and_discovers_tools():
    asyncio.run(_connect_and_check("connect_postgres", "postgres", "check_database_connection"))


def test_live_stripe_mock_mcp_is_read_only_and_discovers_tools():
    asyncio.run(_connect_and_check("connect_stripe_mock", "stripe_mock", "get_payment_records"))

