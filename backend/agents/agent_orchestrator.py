"""Deterministic routing and status reporting for NEXUS-AI agents."""

from __future__ import annotations

import asyncio
import inspect
import re
from dataclasses import asdict, dataclass
from typing import Awaitable, Callable, Literal

from backend.agents.agent_intelligence import (
    AgentName,
    analyze_intent,
    retrieve_sources,
    verify_evidence,
)
from backend.agents.agent_execution import AgentExecutionTimeoutError
from backend.observability import emit, evaluate_response_quality, fingerprint, new_trace_id
from backend.agents.business_intelligence_agent import run_business_intelligence_agent
from backend.agents.customer_operations_agent import run_customer_operations_agent
from backend.agents.devops_agent import run_devops_agent
from backend.auth.models import AuthenticatedUser, require_customer_id

_CUSTOMER_ALLOWED_AGENTS: frozenset[AgentName] = frozenset({"customer_operations"})


Status = Literal[
    "completed", "partial", "failed", "timed_out", "invalid", "needs_clarification"
]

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
    source_references: tuple[str, ...] = ()
    evidence_verified: bool = False
    uncertainty: tuple[str, ...] = ()
    collaborating_agents: tuple[AgentName, ...] = ()
    quality_score: float = 0.0
    quality_flags: tuple[str, ...] = ()

    def as_dict(self) -> dict[str, object]:
        return asdict(self)


@dataclass
class ConversationMemory:
    """Caller-owned bounded conversation state; no global cross-request memory."""

    max_turns: int = 10
    turns: list[tuple[str, AgentName | None, str]] | None = None

    def __post_init__(self) -> None:
        if self.max_turns < 1:
            self.max_turns = 1
        if self.turns is None:
            self.turns = []

    @property
    def last_agent(self) -> AgentName | None:
        return self.turns[-1][1] if self.turns else None

    def add(self, question: str, result: AgentRunResult) -> None:
        assert self.turns is not None
        self.turns.append((question, result.agent, result.message[:2000]))
        del self.turns[:-self.max_turns]

    def context(self) -> tuple[dict[str, str | None], ...]:
        assert self.turns is not None
        return tuple(
            {"question": question, "agent": agent, "summary": summary}
            for question, agent, summary in self.turns
        )


def _normalize_question(question: str) -> str:
    return re.sub(r"\s+", " ", question.strip().casefold())


def validate_question(question: object) -> str | None:
    if not isinstance(question, str):
        return "Question must be a string."
    if not question.strip():
        return "Please provide a question for one of the NEXUS-AI agents."
    if len(question) > MAX_QUESTION_LENGTH:
        return f"Question exceeds the {MAX_QUESTION_LENGTH}-character limit."
    if any(ord(character) < 32 and character not in "\t\n\r" for character in question):
        return "Question contains unsupported control characters."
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


async def _invoke_runner(
    runner: Callable[..., Awaitable[str]],
    question: str,
    user_context: AuthenticatedUser | None,
) -> str:
    params = inspect.signature(runner).parameters
    if "user_context" in params:
        return await runner(question, user_context=user_context)
    return await runner(question)


async def _execute_agent(
    agent: AgentName,
    question: str,
    matched_terms: tuple[str, ...],
    source_references: tuple[str, ...],
    *,
    user_context: AuthenticatedUser | None = None,
) -> AgentRunResult:
    trace_id = new_trace_id()
    emit("orchestrator.agent.started", trace_id=trace_id, agent=agent, question_id=fingerprint(question))
    try:
        response = await _invoke_runner(_RUNNERS[agent], question, user_context)
    except AgentExecutionTimeoutError as error:
        return AgentRunResult(
            status="timed_out",
            agent=agent,
            message=(
                f"{agent.replace('_', ' ').title()} investigation timed out. "
                "No complete result is available."
            ),
            matched_terms=matched_terms,
            error_category=_safe_error_category(error),
            source_references=source_references,
            uncertainty=("The agent exceeded its bounded execution deadline.",),
            quality_score=0.0,
            quality_flags=("non_completed_execution",),
        )
    except asyncio.CancelledError:
        raise
    except Exception as error:
        return AgentRunResult(
            status="failed",
            agent=agent,
            message=(
                f"{agent.replace('_', ' ').title()} investigation failed. "
                "No unsupported findings are available."
            ),
            matched_terms=matched_terms,
            error_category=_safe_error_category(error),
            source_references=source_references,
            uncertainty=("The agent did not return complete evidence.",),
            quality_score=0.0,
            quality_flags=("non_completed_execution",),
        )

    verification = verify_evidence("completed", str(response))
    quality = evaluate_response_quality(str(response))
    emit("orchestrator.agent.completed", trace_id=trace_id, agent=agent, quality_score=quality["score"])
    return AgentRunResult(
        status="completed",
        agent=agent,
        message=str(response),
        matched_terms=matched_terms,
        source_references=source_references,
        evidence_verified=verification.verified,
        uncertainty=verification.uncertainty,
        quality_score=quality["score"],
        quality_flags=quality["flags"],
    )


def _combined_message(results: tuple[AgentRunResult, ...]) -> str:
    sections = ["Multi-agent evidence synthesis (preserve each source separately):"]
    for result in results:
        label = result.agent.replace("_", " ").title() if result.agent else "Agent"
        sections.append(
            f"\n[{label} | status={result.status} | verified={result.evidence_verified}]\n"
            f"{result.message}"
        )
    return "\n".join(sections)


async def run_agent_orchestrator(
    question: str,
    memory: ConversationMemory | None = None,
    *,
    user_context: AuthenticatedUser | None = None,
) -> AgentRunResult:
    """Validate, intelligently route and execute one or more existing runners."""
    validation_error = validate_question(question)
    if validation_error:
        return AgentRunResult(
            status="invalid",
            agent=None,
            message=validation_error,
            error_category="invalid_input",
        )

    is_customer = user_context is not None and user_context.role == "CUSTOMER"
    if user_context is not None and user_context.role not in ("ADMIN", "CUSTOMER"):
        return AgentRunResult(
            status="invalid",
            agent=None,
            message="Authenticated role is not authorized to invoke agents.",
            error_category="permission_or_authentication",
        )
    if is_customer:
        try:
            require_customer_id(user_context)  # type: ignore[arg-type]
        except PermissionError:
            return AgentRunResult(
                status="invalid",
                agent=None,
                message="A valid authenticated customer identity is required.",
                error_category="permission_or_authentication",
            )

    prior_agent = memory.last_agent if memory else None
    analysis = analyze_intent(
        question,
        prior_agent=prior_agent,
        role=user_context.role if user_context is not None else None,
    )
    trace_id = new_trace_id()
    emit(
        "orchestrator.routing",
        trace_id=trace_id,
        question_id=fingerprint(question),
        agents=analysis.agents,
        complexity=analysis.complexity,
        confidence=analysis.confidence,
    )
    if not analysis.agents:
        matched_terms = tuple(
            term
            for _, terms in analysis.matched_terms
            for term in terms
        )
        return AgentRunResult(
            status="needs_clarification",
            agent=None,
            message=analysis.reason,
            matched_terms=matched_terms,
            error_category="ambiguous_or_unsupported_intent",
        )

    # Hard role-based agent authorization BEFORE opening any MCP session.
    if is_customer:
        disallowed = tuple(agent for agent in analysis.agents if agent not in _CUSTOMER_ALLOWED_AGENTS)
        if disallowed:
            emit(
                "orchestrator.authorization_denied",
                trace_id=trace_id,
                role="CUSTOMER",
                requested_agents=analysis.agents,
            )
            return AgentRunResult(
                status="invalid",
                agent=None,
                message=(
                    "Your account is only authorized to use Customer Operations "
                    "for your own orders, payments and support complaints."
                ),
                error_category="permission_or_authentication",
            )

    sources = retrieve_sources(question, analysis.agents)
    source_references = tuple(f"{source.source_id} ({source.location})" for source in sources)
    matched_by_agent = dict(analysis.matched_terms)

    if len(analysis.agents) == 1:
        agent = analysis.agents[0]
        result = await _execute_agent(
            agent,
            question,
            matched_by_agent.get(agent, ()),
            source_references,
            user_context=user_context,
        )
    else:
        outcomes = await asyncio.gather(
            *(
                _execute_agent(
                    agent,
                    question,
                    matched_by_agent.get(agent, ()),
                    source_references,
                    user_context=user_context,
                )
                for agent in analysis.agents
            ),
            return_exceptions=False,
        )
        results = tuple(outcomes)
        failures = tuple(result for result in results if result.status != "completed")
        uncertainties = tuple(
            message
            for result in results
            for message in result.uncertainty
        )
        result = AgentRunResult(
            status="partial" if failures else "completed",
            agent=None,
            message=_combined_message(results),
            matched_terms=tuple(
                term for terms in matched_by_agent.values() for term in terms
            ),
            error_category="partial_agent_failure" if failures else None,
            source_references=source_references,
            evidence_verified=not failures and all(result.evidence_verified for result in results),
            uncertainty=uncertainties,
            collaborating_agents=analysis.agents,
            quality_score=min((item.quality_score for item in results), default=0.0),
            quality_flags=tuple(flag for item in results for flag in item.quality_flags),
        )

        emit(
            "orchestrator.collaboration",
            trace_id=trace_id,
            agents=analysis.agents,
            status=result.status,
            successful_agents=sum(item.status == "completed" for item in results),
        )

    if memory is not None:
        memory.add(question, result)
    return result
