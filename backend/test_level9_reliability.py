"""Deterministic Level 9 reliability, evaluation and concurrency coverage."""

from __future__ import annotations

import asyncio

import pytest

from backend.agents.agent_orchestrator import AgentRunResult, run_agent_orchestrator
from backend.agents.agent_intelligence import verify_evidence
from backend.observability import evaluate_response_quality


def test_all_three_agents_collaborate_and_preserve_source_evidence(monkeypatch):
    calls: list[str] = []

    async def runner(name, question):
        calls.append(name)
        return f"{name} evidence for the requested investigation"

    async def run():
        monkeypatch.setattr(
            "backend.agents.agent_orchestrator._RUNNERS",
            {
                "business_intelligence": lambda q: runner("business_intelligence", q),
                "devops": lambda q: runner("devops", q),
                "customer_operations": lambda q: runner("customer_operations", q),
            },
        )
        return await run_agent_orchestrator(
            "Correlate revenue, a failed GitHub deployment and unresolved payment complaints together."
        )

    result = asyncio.run(run())
    assert result.status == "completed"
    assert set(calls) == {"business_intelligence", "devops", "customer_operations"}
    assert result.evidence_verified is True
    assert all(name.replace("_", " ").title() in result.message for name in calls)


def test_concurrent_requests_are_isolated_under_mock_load(monkeypatch):
    async def runner(question):
        await asyncio.sleep(0.001)
        return f"evidence:{question}"

    async def run():
        monkeypatch.setattr(
            "backend.agents.agent_orchestrator._RUNNERS",
            {"business_intelligence": runner, "devops": runner, "customer_operations": runner},
        )
        results = await asyncio.gather(
            *(run_agent_orchestrator(f"What was revenue in month {index}?") for index in range(40))
        )
        return results

    results = asyncio.run(run())
    assert len(results) == 40
    assert {result.message for result in results} == {
        f"evidence:What was revenue in month {index}?" for index in range(40)
    }


@pytest.mark.parametrize("failure", [RuntimeError("MCP unavailable"), TimeoutError("LLM timeout")])
def test_failure_injection_returns_sanitized_partial_result(monkeypatch, failure):
    async def good(question):
        return "confirmed GitHub evidence"

    async def bad(question):
        raise failure

    async def run():
        monkeypatch.setattr(
            "backend.agents.agent_orchestrator._RUNNERS",
            {
                "business_intelligence": good,
                "devops": good,
                "customer_operations": bad,
            },
        )
        return await run_agent_orchestrator(
            "Correlate revenue and unresolved payment complaints together."
        )

    result = asyncio.run(run())
    assert result.status == "partial"
    assert "confirmed GitHub evidence" in result.message
    assert "MCP unavailable" not in result.message
    assert "LLM timeout" not in result.message
    assert result.error_category == "partial_agent_failure"


def test_evidence_quality_evaluation_is_deterministic_and_non_factual():
    first = evaluate_response_quality("The tool returned an unavailable result.")
    second = evaluate_response_quality("The tool returned an unavailable result.")
    assert first == second
    assert "contains_uncertainty_or_failure_language" in first["flags"]
    assert first["grounding_checked"] is True


def test_evidence_verification_rejects_missing_or_incomplete_results():
    assert verify_evidence("failed", "anything").verified is False
    assert verify_evidence("completed", "").verified is False
    assert verify_evidence("completed", "confirmed evidence").verified is True


def test_read_only_security_contract_rejects_control_characters():
    from backend.agents.agent_orchestrator import validate_question

    assert validate_question("safe question\x00")
    assert validate_question("safe question") is None
