import asyncio
from unittest.mock import AsyncMock, patch

import pytest

from backend.agents.agent_execution import AgentExecutionTimeoutError
from backend.agents.agent_orchestrator import (
    MAX_QUESTION_LENGTH,
    route_agent_request,
    run_agent_orchestrator,
    validate_question,
)


@pytest.mark.parametrize(
    ("question", "agent"),
    [
        ("Why did revenue decrease in the sales report?", "business_intelligence"),
        ("Investigate the latest failed GitHub deployment workflow.", "devops"),
        ("Find unresolved payment complaints and support tickets.", "customer_operations"),
    ],
)
def test_route_agent_request_to_each_agent(question, agent):
    decision = route_agent_request(question)
    assert decision.agent == agent
    assert decision.matched_terms


def test_router_requires_clarification_for_unsupported_or_equal_intent():
    assert route_agent_request("Tell me something interesting").agent is None
    ambiguous = route_agent_request("Investigate payment failure analysis and unresolved complaint")
    assert ambiguous.agent is None
    assert ambiguous.matched_terms


def test_validate_question_rejects_invalid_input():
    assert validate_question(None)
    assert validate_question("   ")
    assert validate_question("x" * (MAX_QUESTION_LENGTH + 1))
    assert validate_question("valid question") is None


def test_invalid_and_unsupported_requests_do_not_invoke_agents():
    async def run():
        with patch("backend.agents.agent_orchestrator._RUNNERS") as runners:
            invalid = await run_agent_orchestrator("")
            unsupported = await run_agent_orchestrator("What is the weather?")
        return invalid, unsupported, runners

    invalid, unsupported, runners = asyncio.run(run())
    assert invalid.status == "invalid"
    assert unsupported.status == "needs_clarification"
    runners.__getitem__.assert_not_called()


def test_orchestrator_executes_selected_runner_and_reports_completion():
    runner = AsyncMock(return_value="Grounded business evidence")

    async def run():
        with patch.dict(
            "backend.agents.agent_orchestrator._RUNNERS",
            {"business_intelligence": runner},
            clear=False,
        ):
            return await run_agent_orchestrator("Why did revenue decrease?")

    result = asyncio.run(run())
    assert result.status == "completed"
    assert result.agent == "business_intelligence"
    assert result.message == "Grounded business evidence"
    runner.assert_awaited_once()


@pytest.mark.parametrize("error", [RuntimeError("MCP tool failed"), RuntimeError("provider unavailable")])
def test_orchestrator_reports_sanitized_failures(error):
    runner = AsyncMock(side_effect=error)

    async def run():
        with patch.dict(
            "backend.agents.agent_orchestrator._RUNNERS",
            {"devops": runner},
            clear=False,
        ):
            return await run_agent_orchestrator("Investigate the GitHub deployment")

    result = asyncio.run(run())
    assert result.status == "failed"
    assert result.agent == "devops"
    assert result.error_category in {"mcp_tool_error", "llm_provider_error"}
    assert "MCP tool failed" not in result.message
    assert "provider unavailable" not in result.message


def test_orchestrator_reports_timeout_without_fallback_or_retry():
    runner = AsyncMock(side_effect=AgentExecutionTimeoutError("deadline"))

    async def run():
        with patch.dict(
            "backend.agents.agent_orchestrator._RUNNERS",
            {"customer_operations": runner},
            clear=False,
        ):
            return await run_agent_orchestrator("Find unresolved payment complaints")

    result = asyncio.run(run())
    assert result.status == "timed_out"
    assert result.error_category == "timeout"
    runner.assert_awaited_once()


def test_concurrent_requests_are_isolated():
    calls = []

    async def runner(question):
        calls.append(question)
        await asyncio.sleep(0.01)
        return f"evidence for {question}"

    async def run():
        with patch.dict(
            "backend.agents.agent_orchestrator._RUNNERS",
            {"business_intelligence": runner},
            clear=False,
        ):
            return await asyncio.gather(
                run_agent_orchestrator("Why did revenue decrease?"),
                run_agent_orchestrator("Compare sales by region."),
            )

    results = asyncio.run(run())
    assert [result.status for result in results] == ["completed", "completed"]
    assert len(calls) == 2
    assert results[0].message != results[1].message


def test_orchestrator_cancellation_propagates():
    started = asyncio.Event()

    async def runner(question):
        started.set()
        await asyncio.sleep(60)

    async def run():
        with patch.dict(
            "backend.agents.agent_orchestrator._RUNNERS",
            {"devops": runner},
            clear=False,
        ):
            task = asyncio.create_task(
                run_agent_orchestrator("Investigate the GitHub deployment")
            )
            await started.wait()
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task

    asyncio.run(run())
