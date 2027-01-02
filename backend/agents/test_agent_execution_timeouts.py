import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from backend.agents.agent_execution import (
    AgentExecutionTimeoutError,
    disconnect_manager_safely,
    get_agent_execution_timeout_seconds,
    get_mcp_tool_timeout_seconds,
    run_agent_graph,
)
from backend.agents.business_intelligence_agent import run_business_intelligence_agent
from backend.agents.customer_operations_agent import run_customer_operations_agent
from backend.agents.devops_agent import run_devops_agent
from backend.agents.mcp_tool_adapter import load_agent_tools
from backend.auth.models import AuthenticatedUser


_TEST_ADMIN = AuthenticatedUser(user_id=1, email="admin@example.com", role="ADMIN", customer_id=None)


class HangingGraph:
    async def ainvoke(self, state):
        await asyncio.sleep(60)


@pytest.mark.parametrize(
    ("runner", "builder_path", "question"),
    [
        (
            run_business_intelligence_agent,
            "backend.agents.business_intelligence_agent.build_business_intelligence_graph",
            "Compare revenue",
        ),
        (
            run_devops_agent,
            "backend.agents.devops_agent.build_devops_graph",
            "Investigate acme/platform deployment",
        ),
        (
            run_customer_operations_agent,
            "backend.agents.customer_operations_agent.build_customer_operations_graph",
            "Find unresolved payment complaints",
        ),
    ],
)
def test_each_agent_timeout_cleans_up_manager(runner, builder_path, question):
    manager = SimpleNamespace(disconnect=AsyncMock())
    builder = AsyncMock(return_value=(HangingGraph(), manager))

    async def run():
        with (
            patch(builder_path, new=builder),
            patch(
                "backend.agents.agent_execution.get_agent_execution_timeout_seconds",
                return_value=0.01,
            ),
            patch(
                "backend.agents.devops_agent.resolve_repository",
                return_value=("acme", "platform"),
            ),
        ):
            with pytest.raises(AgentExecutionTimeoutError, match="timed out"):
                await runner(question, user_context=_TEST_ADMIN)

    asyncio.run(run())
    manager.disconnect.assert_awaited_once()


def test_agent_cancellation_propagates_and_cleans_up():
    manager = SimpleNamespace(disconnect=AsyncMock())
    builder = AsyncMock(return_value=(HangingGraph(), manager))

    async def run():
        with (
            patch(
                "backend.agents.customer_operations_agent.build_customer_operations_graph",
                new=builder,
            ),
            patch(
                "backend.agents.agent_execution.get_agent_execution_timeout_seconds",
                return_value=10,
            ),
        ):
            task = asyncio.create_task(
                run_customer_operations_agent("Find payment complaints", user_context=_TEST_ADMIN)
            )
            await asyncio.sleep(0.01)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task

    asyncio.run(run())
    manager.disconnect.assert_awaited_once()


def test_timeout_configuration_uses_positive_values_and_safe_defaults(monkeypatch):
    monkeypatch.setenv("NEXUS_AGENT_TIMEOUT_SECONDS", "12.5")
    monkeypatch.setenv("NEXUS_MCP_TOOL_TIMEOUT_SECONDS", "4")
    assert get_agent_execution_timeout_seconds() == 12.5
    assert get_mcp_tool_timeout_seconds() == 4.0

    monkeypatch.setenv("NEXUS_AGENT_TIMEOUT_SECONDS", "invalid")
    monkeypatch.setenv("NEXUS_MCP_TOOL_TIMEOUT_SECONDS", "0")
    assert get_agent_execution_timeout_seconds() == 300.0
    assert get_mcp_tool_timeout_seconds() == 60.0


def test_mcp_tool_timeout_cancels_call_and_reports_timeout():
    cancelled = asyncio.Event()

    class HangingSession:
        async def list_tools(self):
            return SimpleNamespace(tools=[mcp_tool])

        async def call_tool(self, name, arguments):
            try:
                await asyncio.sleep(60)
            except asyncio.CancelledError:
                cancelled.set()
                raise

    mcp_tool = SimpleNamespace(
        name="read_only_tool",
        description="A read-only test tool",
        input_schema={"type": "object", "properties": {}},
    )
    manager = SimpleNamespace(
        sessions={"test": HangingSession()},
    )

    async def run():
        with patch(
            "backend.agents.mcp_tool_adapter.get_mcp_tool_timeout_seconds",
            return_value=0.01,
        ):
            tools = await load_agent_tools(manager, ["test"])
            with pytest.raises(Exception, match="timed out"):
                await tools[0].ainvoke({})

    asyncio.run(run())
    assert cancelled.is_set()


def test_build_and_invoke_share_one_overall_deadline():
    manager = SimpleNamespace(disconnect=AsyncMock())

    class SlowGraph:
        async def ainvoke(self, state):
            await asyncio.sleep(0.04)
            return {"messages": []}

    async def slow_builder():
        await asyncio.sleep(0.04)
        return SlowGraph(), manager

    async def run():
        with patch(
            "backend.agents.agent_execution.get_agent_execution_timeout_seconds",
            return_value=0.06,
        ):
            with pytest.raises(AgentExecutionTimeoutError, match="timed out"):
                await run_agent_graph(slow_builder(), {}, "Test")

    asyncio.run(run())
    manager.disconnect.assert_awaited_once()


def test_cleanup_timeout_cancels_and_awaits_cleanup_task():
    cancelled = asyncio.Event()

    class SlowManager:
        async def disconnect(self):
            try:
                await asyncio.sleep(60)
            except asyncio.CancelledError:
                cancelled.set()
                raise

    async def run():
        with patch(
            "backend.agents.agent_execution._configured_timeout",
            return_value=0.01,
        ):
            await disconnect_manager_safely(SlowManager())

    asyncio.run(run())
    assert cancelled.is_set()
