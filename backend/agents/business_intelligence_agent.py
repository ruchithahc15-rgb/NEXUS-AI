from typing import TypedDict, Annotated
from langchain_core.messages import BaseMessage, SystemMessage
from langgraph.graph.message import add_messages
from langgraph.prebuilt import ToolNode
from langgraph.graph import END
from langgraph.graph import StateGraph, START

from backend.llm.llm_fallback import ainvoke_with_fallback
from backend.mcp_servers.client_manager import MCPClientManager
from backend.agents.agent_execution import disconnect_manager_safely, run_agent_graph
from backend.agents.mcp_tool_adapter import filter_read_only_tools, load_agent_tools
from backend.auth.models import AuthenticatedUser


def _require_admin_user_context(user_context: AuthenticatedUser | None) -> AuthenticatedUser:
    if not isinstance(user_context, AuthenticatedUser) or user_context.role != "ADMIN":
        raise PermissionError("Administrator user_context is required for Business Intelligence.")
    return user_context


BI_READ_ONLY_TOOLS = frozenset({
    "postgres__check_database_connection",
    "postgres__get_monthly_sales",
    "postgres__get_revenue_comparison",
    "postgres__get_payment_failure_analysis",
    "postgres__get_product_revenue_analysis",
    "postgres__get_regional_revenue_analysis",
    "postgres__get_unresolved_payment_complaints",
    "postgres__get_complaint_summary",
    "stripe_mock__get_payment_records",
    "stripe_mock__get_payment_details",
    "stripe_mock__get_payment_summary",
    "stripe_mock__get_payment_failure_analysis",
    "stripe_mock__get_support_tickets",
    "stripe_mock__get_payment_related_complaints",
    "stripe_mock__get_payment_issue_overview",
})

BI_SYSTEM_PROMPT = """
You are NEXUS-AI, an expert Business Intelligence Analyst.

Your responsibilities:
1. Understand the user's business question.
2. Use available MCP tools to retrieve relevant business data.
3. Analyze revenue, sales, orders, products, regions and payment failures.
4. Identify the main reasons behind business changes.
5. Support conclusions with actual retrieved data.
6. Never invent numbers or make unsupported assumptions.
7. Present findings in clear, structured and simple business language.
8. Distinguish between total orders, product sales, and order items.
9. Never add category-level sales counts to calculate total orders.
10. Use the revenue comparison tool for overall order counts.
11. Use product revenue analysis only for category-level comparisons.

When analyzing sales trends:
- Compare the requested time periods.
- Identify the biggest contributing factors.
- Highlight unusual changes.
- Provide actionable business recommendations.

If data is unavailable, clearly mention it.
"""

class BusinessIntelligenceState(TypedDict):
    messages: Annotated[list[BaseMessage], add_messages]

async def load_business_intelligence_tools(
    user_context: AuthenticatedUser | None = None,
):
    _require_admin_user_context(user_context)
    manager = MCPClientManager()

    try:
        # Connect to PostgreSQL
        await manager.connect_postgres()

        # Connect to Stripe Mock
        await manager.connect_stripe_mock()

        # Convert MCP tools into LangChain tools
        tools = await load_agent_tools(
            manager,
            ["postgres", "stripe_mock"]
        )

        return manager, filter_read_only_tools(tools, BI_READ_ONLY_TOOLS)

    except BaseException:
        await disconnect_manager_safely(manager)
        raise

async def call_llm(state: BusinessIntelligenceState, tools):
    messages = [
        SystemMessage(content=BI_SYSTEM_PROMPT),
        *state["messages"]
    ]

    response = await ainvoke_with_fallback(
        messages=messages,
        tools=tools
    )

    return {"messages": [response]}

def create_tool_node(tools):
    return ToolNode(tools)

def should_continue(state: BusinessIntelligenceState):
    last_message = state["messages"][-1]

    if last_message.tool_calls:
        return "tools"

    return END

async def build_business_intelligence_graph(
    user_context: AuthenticatedUser | None = None,
):
    user = _require_admin_user_context(user_context)
    manager, tools = await load_business_intelligence_tools(user)
    try:
        graph = StateGraph(BusinessIntelligenceState)

        async def agent_node(state):
            return await call_llm(state, tools)

        graph.add_node("agent", agent_node)
        graph.add_node("tools", create_tool_node(tools))

        graph.add_edge(START, "agent")

        graph.add_conditional_edges(
            "agent",
            should_continue,
            {
                "tools": "tools",
                END: END,
            }
        )

        graph.add_edge("tools", "agent")

        return graph.compile(), manager
    except BaseException:
        await disconnect_manager_safely(manager)
        raise

async def run_business_intelligence_agent(
    question: str,
    *,
    user_context: AuthenticatedUser | None = None,
):
    user = _require_admin_user_context(user_context)
    result = await run_agent_graph(
        build_business_intelligence_graph(user),
        {
            "messages": [
                ("user", question)
            ]
        },
        "Business Intelligence",
    )
    return result["messages"][-1].content
