from typing import TypedDict, Annotated
from langchain_core.messages import BaseMessage, SystemMessage
from langgraph.graph.message import add_messages
from langgraph.prebuilt import ToolNode
from langgraph.graph import END
from langgraph.graph import StateGraph, START

from backend.llm.llm_fallback import ainvoke_with_fallback
from backend.mcp_servers.client_manager import MCPClientManager
from backend.agents.mcp_tool_adapter import load_agent_tools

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

async def load_business_intelligence_tools():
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

        return manager, tools

    except Exception:
        await manager.disconnect()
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

async def build_business_intelligence_graph():
    manager, tools = await load_business_intelligence_tools()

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

async def run_business_intelligence_agent(question: str):
    graph, manager = await build_business_intelligence_graph()

    try:
        result = await graph.ainvoke({
            "messages": [
                ("user", question)
            ]
        })

        return result["messages"][-1].content

    finally:
        await manager.disconnect()