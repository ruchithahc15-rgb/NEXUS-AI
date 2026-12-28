
from typing import TypedDict, Annotated
from urllib import response

from langchain_core.messages import BaseMessage, SystemMessage
from langgraph.graph.message import add_messages
from langgraph.prebuilt import ToolNode
from langgraph.graph import END, StateGraph, START

from backend.llm.llm_fallback import ainvoke_with_fallback
from backend.mcp_servers.client_manager import MCPClientManager
from backend.agents.mcp_tool_adapter import load_agent_tools


DEVOPS_SYSTEM_PROMPT = """
You are NEXUS-AI, an expert DevOps Investigation Agent.

Your responsibilities:
1. Understand the user's DevOps or deployment-related question.
2. Use available MCP tools to investigate GitHub, Jira and Slack.
3. Investigate failed deployments, workflow runs and repository changes.
4. Identify relevant errors and possible causes using retrieved evidence.
5. Connect deployment failures with relevant Jira issues when possible.
6. Use Slack information as supporting incident context.
7. Never invent deployment statuses, errors or findings.
8. Clearly distinguish confirmed facts from possible causes.
9. Present findings in clear, structured language.
10. If information is unavailable, clearly mention it.

Investigation guidelines:
- Start with the information most relevant to the user's question.
- Use multiple tools when necessary to verify findings.
- Include relevant repository, workflow or issue references.
- Explain the likely cause and suggest practical next steps.

GitHub investigation rules:
- For commit history, use list_commits.
- For individual commit details, use get_commit.
- For workflow discovery, use actions_list with method="list_workflows".
- For workflow run history, use actions_list with method="list_workflow_runs".
- For workflow details, use actions_get.
- For failed job logs, use get_job_logs.
- Never use get_file_contents to investigate commit history or workflow status.
- Never invent repository paths, workflow IDs, run IDs or job IDs.
- Do not claim workflows are absent unless list_workflows confirms this.
- Clearly distinguish between missing workflows and missing workflow runs.

Safety guidelines:
- Do not modify repositories, deployments or Jira issues.
- Do not send Slack messages or trigger workflows.
- Only perform investigation and read-only actions unless the user explicitly authorizes an action.
"""


class DevOpsState(TypedDict):
    messages: Annotated[list[BaseMessage], add_messages]


async def load_devops_tools():
    manager = MCPClientManager()

    try:
        await manager.connect_github()
        await manager.connect_jira()
        await manager.connect_slack()

        tools = await load_agent_tools(
            manager,
            ["github", "jira", "slack"]
        )

        return manager, tools


    except Exception:
        await manager.disconnect()
        raise


async def call_llm(state: DevOpsState, tools):
    messages = [
        SystemMessage(content=DEVOPS_SYSTEM_PROMPT),
        *state["messages"]
    ]

    response = await ainvoke_with_fallback(
        messages=messages,
        tools=tools
    )

    return {"messages": [response]}


def create_tool_node(tools):
    return ToolNode(tools)


def should_continue(state: DevOpsState):
    last_message = state["messages"][-1]

    if last_message.tool_calls:
        return "tools"

    return END


async def build_devops_graph():
    manager, tools = await load_devops_tools()

    graph = StateGraph(DevOpsState)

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


async def run_devops_agent(question: str):
    graph, manager = await build_devops_graph()

    try:
        result = await graph.ainvoke({
            "messages": [
                ("user", question)
            ]
        })

        return result["messages"][-1].content

    finally:
        await manager.disconnect()
