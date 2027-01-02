import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from backend.agents.business_intelligence_agent import load_business_intelligence_tools
from backend.agents.customer_operations_agent import load_customer_operations_tools
from backend.agents.devops_agent import load_devops_tools
from backend.agents.mcp_tool_adapter import filter_read_only_tools
from backend.auth.models import AuthenticatedUser


_TEST_ADMIN = AuthenticatedUser(user_id=1, email="admin@example.com", role="ADMIN", customer_id=None)


class NamedTool:
    def __init__(self, name):
        self.name = name


def test_filter_read_only_tools_excludes_unknown_names():
    tools = [NamedTool("approved"), NamedTool("unknown"), NamedTool("create_issue")]
    result = filter_read_only_tools(tools, {"approved"})
    assert [tool.name for tool in result] == ["approved"]


@pytest.mark.parametrize(
    ("module", "loader", "connections", "approved"),
    [
        (
            "backend.agents.business_intelligence_agent",
            load_business_intelligence_tools,
            ("connect_postgres", "connect_stripe_mock"),
            "postgres__get_monthly_sales",
        ),
        (
            "backend.agents.devops_agent",
            load_devops_tools,
            ("connect_github", "connect_jira", "connect_slack"),
            "github__actions_list",
        ),
        (
            "backend.agents.customer_operations_agent",
            load_customer_operations_tools,
            ("connect_postgres", "connect_stripe_mock"),
            "stripe_mock__get_payment_details",
        ),
    ],
)
def test_each_agent_loader_enforces_explicit_read_only_allowlist(
    module, loader, connections, approved
):
    manager = SimpleNamespace(disconnect=AsyncMock())
    for connection in connections:
        setattr(manager, connection, AsyncMock())

    discovered = [
        NamedTool(approved),
        NamedTool("create_or_update_record"),
        NamedTool("unknown__future_tool"),
    ]

    async def run():
        with (
            patch(f"{module}.MCPClientManager", return_value=manager),
            patch(f"{module}.load_agent_tools", new=AsyncMock(return_value=discovered)),
        ):
            return await loader(user_context=_TEST_ADMIN)

    result_manager, tools = asyncio.run(run())
    assert result_manager is manager
    assert [tool.name for tool in tools] == [approved]
