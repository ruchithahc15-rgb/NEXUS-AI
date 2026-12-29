import asyncio
from unittest.mock import AsyncMock, patch

import pytest

from backend.agents.agent_execution import AgentExecutionTimeoutError
from backend.agents.agent_orchestrator import (
    ConversationMemory,
    MAX_QUESTION_LENGTH,
    route_agent_request,
    run_agent_orchestrator,
    validate_question,
)
from backend.agents.agent_intelligence import analyze_intent, retrieve_sources, verify_evidence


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


def test_advanced_intent_recognizes_collaboration_request():
    analysis = analyze_intent(
        "Correlate the failed GitHub deployment with Jira incidents and customer payment complaints."
    )
    assert analysis.complexity == "multi"
    assert set(analysis.agents) == {"devops", "customer_operations"}
    assert analysis.confidence > 0


def test_conversation_memory_routes_a_follow_up_to_the_previous_agent():
    memory = ConversationMemory(max_turns=2)
    memory.add(
        "Why did revenue decrease?",
        type("Result", (), {"agent": "business_intelligence", "message": "evidence"})(),
    )
    analysis = analyze_intent("What about the previous period?", memory.last_agent)
    assert analysis.agents == ("business_intelligence",)
    assert analysis.matched_terms[0][1] == ("conversation context",)


def test_rag_retrieval_returns_implementation_source_references():
    sources = retrieve_sources(
        "Investigate GitHub deployment failures with Jira and Slack",
        ("devops",),
    )
    assert sources
    assert {source.source_id for source in sources} >= {
        "github.actions", "jira.search", "slack.context"
    }
    assert all(source.location for source in sources)


def test_evidence_verification_marks_empty_and_incomplete_results_uncertain():
    verified = verify_evidence("completed", "Workflow discovery returned a valid empty result.")
    incomplete = verify_evidence("failed", "No complete result is available.")
    assert verified.verified is True
    assert verified.uncertainty
    assert incomplete.verified is False
    assert incomplete.uncertainty


def test_multi_agent_orchestration_preserves_partial_failure_and_sources():
    devops = AsyncMock(return_value="GitHub evidence")
    customer = AsyncMock(side_effect=RuntimeError("MCP unavailable"))

    async def run():
        with patch.dict(
            "backend.agents.agent_orchestrator._RUNNERS",
            {"devops": devops, "customer_operations": customer},
            clear=False,
        ):
            return await run_agent_orchestrator(
                "Correlate the failed GitHub deployment and customer payment complaints."
            )

    result = asyncio.run(run())
    assert result.status == "partial"
    assert result.collaborating_agents == ("devops", "customer_operations")
    assert "GitHub evidence" in result.message
    assert "No unsupported findings" in result.message
    assert result.source_references
    assert result.error_category == "partial_agent_failure"


def test_memory_is_updated_with_structured_orchestration_result():
    memory = ConversationMemory(max_turns=1)
    runner = AsyncMock(return_value="Grounded revenue evidence")

    async def run():
        with patch.dict(
            "backend.agents.agent_orchestrator._RUNNERS",
            {"business_intelligence": runner},
            clear=False,
        ):
            return await run_agent_orchestrator("Why did revenue decrease?", memory)

    result = asyncio.run(run())
    assert result.evidence_verified is True
    assert memory.last_agent == "business_intelligence"
    assert memory.context()[0]["summary"] == "Grounded revenue evidence"
