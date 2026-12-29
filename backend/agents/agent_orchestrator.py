"""Deterministic routing and status reporting for NEXUS-AI agents."""

from __future__ import annotations

import asyncio
import re
from dataclasses import asdict, dataclass
from typing import Awaitable, Callable, Literal

from backend.agents.agent_execution import AgentExecutionTimeoutError
from backend.agents.business_intelligence_agent import run_business_intelligence_agent
from backend.agents.customer_operations_agent import run_customer_operations_agent
from backend.agents.devops_agent import run_devops_agent


AgentName = Literal["business_intelligence", "devops", "customer_operations"]
Status = Literal["completed", "failed", "timed_out", "invalid", "needs_clarification"]

MAX_QUESTION_LENGTH = 4000

_INTENT_TERMS: dict[AgentName, tuple[str, ...]] = {
    "devops": (
        "github", "workflow", "workflows", "deployment", "deployments", "ci/cd",
        "pipeline", "build failure", "release blocker", "jira", "slack incident",
    ),
    "customer_operations": (
        "unresolved complaint", "payment complaint", "payment support", "payment ticket",
        "customer complaint", "support ticket", "customer payment", "refund request",
    ),
    "business_intelligence": (
        "revenue", "sales", "order count", "orders", "product revenue", "product sales",
        "category", "regional revenue", "region", "payment failure analysis", "monthly sales",
    ),
}

_RUNNERS: dict[AgentName, Callable[[str], Awaitable[str]]] = {
    "business_intelligence": run_business_intelligence_agent,
    "devops": run_devops_agent,
    "customer_operations": run_customer_operations_agent,
}


@dataclass(frozen=True)
class RoutingDecision:
    agent: AgentName | None
    matched_terms: tuple[str, ...] = ()
    reason: str = ""


@dataclass(frozen=True)
class AgentRunResult:
    status: Status
    agent: AgentName | None
    message: str
    matched_terms: tuple[str, ...] = ()
    error_category: str | None = None

    def as_dict(self) -> dict[str, object]:
        return asdict(self)


def _normalize_question(question: str) -> str:
    return re.sub(r"\s+", " ", question.strip().casefold())


def validate_question(question: object) -> str | None:
    if not isinstance(question, str):
        return "Question must be a string."
    if not question.strip():
        return "Please provide a question for one of the NEXUS-AI agents."
    if len(question) > MAX_QUESTION_LENGTH:
        return f"Question exceeds the {MAX_QUESTION_LENGTH}-character limit."
    return None


def route_agent_request(question: str) -> RoutingDecision:
    """Route using explicit domain terms; never guess between equal domains."""
    normalized = _normalize_question(question)
    scores: dict[AgentName, list[str]] = {agent: [] for agent in _INTENT_TERMS}
    for agent, terms in _INTENT_TERMS.items():
        for term in terms:
            if term in normalized:
                scores[agent].append(term)

    ranked = sorted(
        scores.items(),
        key=lambda item: len(item[1]),
        reverse=True,
    )
    if not ranked or not ranked[0][1]:
        return RoutingDecision(
            agent=None,
            reason="No supported Business Intelligence, DevOps or Customer Operations intent was detected.",
        )
    if len(ranked) > 1 and len(ranked[0][1]) == len(ranked[1][1]):
        return RoutingDecision(
            agent=None,
            matched_terms=tuple(ranked[0][1] + ranked[1][1]),
            reason="The question matches multiple agents equally; please identify the intended operational domain.",
        )
    return RoutingDecision(
        agent=ranked[0][0],
        matched_terms=tuple(ranked[0][1]),
        reason="Matched the strongest supported operational intent.",
    )


def _safe_error_category(error: Exception) -> str:
    text = str(error).casefold()
    if isinstance(error, AgentExecutionTimeoutError) or "timed out" in text or "timeout" in text:
        return "timeout"
    if "permission" in text or "unauthorized" in text or "authentication" in text:
        return "permission_or_authentication"
    if "mcp" in text or "tool" in text:
        return "mcp_tool_error"
    if "llm" in text or "provider" in text:
        return "llm_provider_error"
    return "agent_execution_error"


async def run_agent_orchestrator(question: str) -> AgentRunResult:
    """Validate, route and execute exactly one existing agent runner."""
    validation_error = validate_question(question)
    if validation_error:
        return AgentRunResult(
            status="invalid",
            agent=None,
            message=validation_error,
            error_category="invalid_input",
        )

    decision = route_agent_request(question)
    if decision.agent is None:
        status: Status = "needs_clarification"
        return AgentRunResult(
            status=status,
            agent=None,
            message=decision.reason,
            matched_terms=decision.matched_terms,
            error_category="ambiguous_or_unsupported_intent",
        )

    try:
        response = await _RUNNERS[decision.agent](question)
    except AgentExecutionTimeoutError as error:
        return AgentRunResult(
            status="timed_out",
            agent=decision.agent,
            message=(
                f"{decision.agent.replace('_', ' ').title()} investigation timed out. "
                "No complete result is available."
            ),
            matched_terms=decision.matched_terms,
            error_category=_safe_error_category(error),
        )
    except asyncio.CancelledError:
        raise
    except Exception as error:
        return AgentRunResult(
            status="failed",
            agent=decision.agent,
            message=(
                f"{decision.agent.replace('_', ' ').title()} investigation failed. "
                "See the reported error category; no unsupported findings are available."
            ),
            matched_terms=decision.matched_terms,
            error_category=_safe_error_category(error),
        )

    return AgentRunResult(
        status="completed",
        agent=decision.agent,
        message=str(response),
        matched_terms=decision.matched_terms,
    )
