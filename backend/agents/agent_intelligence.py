"""Dependency-light intelligence primitives for Level 6 orchestration."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Literal


AgentName = Literal["business_intelligence", "devops", "customer_operations"]


@dataclass(frozen=True)
class SourceReference:
    source_id: str
    title: str
    location: str
    relevance: str


@dataclass(frozen=True)
class IntentAnalysis:
    agents: tuple[AgentName, ...]
    scores: tuple[tuple[AgentName, int], ...]
    matched_terms: tuple[tuple[AgentName, tuple[str, ...]], ...]
    confidence: float
    complexity: Literal["single", "multi", "ambiguous", "unsupported"]
    reason: str


@dataclass(frozen=True)
class EvidenceVerification:
    verified: bool
    uncertainty: tuple[str, ...] = ()


_TERMS: dict[AgentName, tuple[tuple[str, int], ...]] = {
    "devops": (
        ("github actions", 3), ("failed deployment", 3), ("deployment", 2),
        ("workflow", 2), ("ci/cd", 2), ("pipeline", 2), ("release blocker", 2),
        ("github", 1), ("jira", 1), ("slack incident", 2),
    ),
    "customer_operations": (
        ("unresolved payment complaint", 3), ("payment complaint", 3),
        ("customer complaint", 3), ("support ticket", 2), ("payment support", 2),
        ("payment issue", 2), ("customer payment", 2), ("refund request", 2),
        ("my payment", 3), ("my payments", 3), ("payment status", 2),
        ("failed payment", 2), ("payment failed", 2), ("payment", 1),
        ("my order", 3), ("my orders", 3), ("order status", 2),
        ("my complaint", 3), ("my complaints", 3), ("my ticket", 3),
        ("my tickets", 3), ("complaint", 2), ("refund", 2),
    ),
    "business_intelligence": (
        ("revenue", 2), ("sales", 2), ("order count", 2), ("orders", 1),
        ("product revenue", 3), ("product sales", 3), ("regional revenue", 3),
        ("region", 1), ("category", 1), ("monthly sales", 3),
        ("payment failure analysis", 3),
    ),
}

_KNOWLEDGE_SOURCES: tuple[SourceReference, ...] = (
    SourceReference(
        "postgres.business_analysis", "PostgreSQL business analysis tools",
        "backend/mcp_servers/postgres_server.py", "sales, revenue and complaint data",
    ),
    SourceReference(
        "stripe.payment_analysis", "Stripe Mock payment and support tools",
        "backend/mcp_servers/stripe_mock_server.py", "payment and support evidence",
    ),
    SourceReference(
        "github.actions", "GitHub Actions MCP tools",
        "backend/mcp_servers/client_manager.py:connect_github", "workflows, runs, jobs and logs",
    ),
    SourceReference(
        "jira.search", "Jira MCP search and resource tools",
        "backend/mcp_servers/client_manager.py:connect_jira", "deployment and incident ticket candidates",
    ),
    SourceReference(
        "slack.context", "Slack MCP search and channel tools",
        "backend/mcp_servers/client_manager.py:connect_slack", "authorized operational discussions",
    ),
)


def _normalize(value: str) -> str:
    return re.sub(r"\s+", " ", value.strip().casefold())


def analyze_intent(
    question: str,
    prior_agent: AgentName | None = None,
    *,
    role: str | None = None,
) -> IntentAnalysis:
    """Score explicit domain terms and select one or more agents conservatively."""
    normalized = _normalize(question)
    details: dict[AgentName, list[str]] = {agent: [] for agent in _TERMS}
    scores: dict[AgentName, int] = {agent: 0 for agent in _TERMS}
    for agent, terms in _TERMS.items():
        for term, weight in terms:
            if term in normalized:
                details[agent].append(term)
                scores[agent] += weight

    # For CUSTOMER callers, prevent substring overlap on "orders" from
    # triggering global Business Intelligence when customer_operations matched
    # personal order/payment terms ("my order", "my orders", "order status").
    if (
        role == "CUSTOMER"
        and scores["customer_operations"] > 0
        and details["business_intelligence"]
        and set(details["business_intelligence"]).issubset({"orders", "order count"})
        and any(t in details["customer_operations"] for t in ("my order", "my orders", "order status"))
    ):
        details["business_intelligence"] = []
        scores["business_intelligence"] = 0

    active = [agent for agent in _TERMS if scores[agent] > 0]
    if not active and prior_agent is not None:
        return IntentAnalysis(
            (prior_agent,), ((prior_agent, 0),), ((prior_agent, ("conversation context",)),),
            0.55, "single", "Used the previous conversation agent for this follow-up question.",
        )
    if not active:
        return IntentAnalysis((), tuple((agent, 0) for agent in _TERMS), (), 0.0, "unsupported", "No supported operational intent was detected.")

    active.sort(key=lambda agent: scores[agent], reverse=True)
    collaboration_markers = (" and ", " also ", " correlate ", " cross-reference ", " together ", " impact ")
    requests_collaboration = any(marker in f" {normalized} " for marker in collaboration_markers)
    if len(active) > 1 and requests_collaboration:
        # Keep collaboration order stable across requests and independent of
        # score magnitude; evidence is presented in the platform's canonical
        # agent order.
        selected = tuple(agent for agent in _TERMS if agent in active)
        complexity: Literal["multi", "ambiguous"] = "multi"
        reason = "The question explicitly spans multiple operational domains."
    elif len(active) > 1 and scores[active[0]] == scores[active[1]]:
        selected = ()
        complexity = "ambiguous"
        reason = "Multiple operational domains match with equal evidence; clarification is required."
    else:
        selected = (active[0],)
        complexity = "single"
        reason = "The strongest explicit operational intent was selected."

    confidence = min(1.0, scores[active[0]] / 6.0) if selected else 0.0
    return IntentAnalysis(
        selected,
        tuple((agent, scores[agent]) for agent in _TERMS),
        tuple((agent, tuple(details[agent])) for agent in active),
        confidence,
        complexity,
        reason,
    )


def retrieve_sources(question: str, agents: tuple[AgentName, ...]) -> tuple[SourceReference, ...]:
    """Lexically retrieve implementation source references without external calls."""
    normalized = _normalize(question)
    selected: list[SourceReference] = []
    for source in _KNOWLEDGE_SOURCES:
        searchable = f"{source.title} {source.relevance}".casefold()
        if any(term in normalized for term in searchable.split() if len(term) > 3):
            selected.append(source)
    if not selected:
        defaults = {
            "business_intelligence": ("postgres.business_analysis", "stripe.payment_analysis"),
            "devops": ("github.actions", "jira.search", "slack.context"),
            "customer_operations": ("postgres.business_analysis", "stripe.payment_analysis"),
        }
        ids = {source_id for agent in agents for source_id in defaults[agent]}
        selected = [source for source in _KNOWLEDGE_SOURCES if source.source_id in ids]
    return tuple(selected[:5])


def verify_evidence(status: str, message: str) -> EvidenceVerification:
    """Conservatively classify whether an agent returned usable evidence."""
    if status != "completed" or not message.strip():
        return EvidenceVerification(False, ("No complete agent result is available.",))
    lowered = message.casefold()
    uncertainty: list[str] = []
    if "valid empty result" in lowered or "no matching" in lowered:
        uncertainty.append("The agent reported an empty or non-matching result.")
    if any(marker in lowered for marker in ("tool unavailable", "lookup failed", "unavailable", "malformed_response")):
        uncertainty.append("The result contains unavailable or malformed evidence.")
    return EvidenceVerification(True, tuple(uncertainty))
