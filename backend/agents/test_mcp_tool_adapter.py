
import asyncio

from backend.mcp_servers.client_manager import MCPClientManager
from backend.agents.mcp_tool_adapter import load_agent_tools


async def run_tests(tools, test_cases, section_title):
    """Run a group of MCP tools through the LangChain adapter."""

    print(f"\n{'=' * 60}", flush=True)
    print(section_title, flush=True)
    print("=" * 60, flush=True)

    for tool_name, arguments in test_cases.items():
        print(f"\nTesting: {tool_name}", flush=True)

        test_tool = next(
            (tool for tool in tools if tool.name == tool_name),
            None,
        )

        if test_tool is None:
            print(f"TOOL NOT FOUND: {tool_name}", flush=True)
            continue

        try:
            result = await test_tool.ainvoke(arguments)
            print("SUCCESS", flush=True)
            print("Result:", result, flush=True)

        except Exception as error:
            print(
                f"FAILED: {type(error).__name__}: {error}",
                flush=True,
            )

    print(f"\n{section_title} completed.", flush=True)


def print_jira_tool_details(tools):
    """Print schemas for the important Jira discovery/read tools."""

    selected_tools = {
        "jira__getAccessibleAtlassianResources",
        "jira__atlassianUserInfo",
        "jira__discover",
        "jira__executeRead",
        "jira__searchJiraIssuesUsingJql",
    }

    print("\nJira tool details:", flush=True)

    for tool in tools:
        if tool.name in selected_tools:
            print(f"\nName: {tool.name}", flush=True)
            print(f"Description: {tool.description}", flush=True)
            print(f"Arguments: {tool.args}", flush=True)


async def main():
    print("MAIN FUNCTION STARTED", flush=True)

    manager = MCPClientManager()

    try:
        # --------------------------------------------------
        # 1. CONNECT TO ALL MCP SERVERS
        # --------------------------------------------------

        print("\nConnecting to PostgreSQL MCP...", flush=True)
        await manager.connect_postgres()

        print("Connecting to Stripe Mock MCP...", flush=True)
        await manager.connect_stripe_mock()

        print("Connecting to GitHub MCP...", flush=True)
        await manager.connect_github()

        print("Connecting to Slack MCP...", flush=True)
        await manager.connect_slack()

        print("Connecting to Jira MCP...", flush=True)
        await manager.connect_jira()

        # --------------------------------------------------
        # 2. LOAD MCP TOOLS INTO LANGCHAIN
        # --------------------------------------------------

        print("\nLoading LangChain tools...", flush=True)

        tools = await load_agent_tools(
            manager,
            [
                "postgres",
                "stripe_mock",
                "github",
                "slack",
                "jira",
            ],
        )

        print(
            f"\nSuccessfully loaded {len(tools)} tools:",
            flush=True,
        )

        for tool in tools:
            print(f"- {tool.name}", flush=True)

        # --------------------------------------------------
        # 3. POSTGRESQL TESTS
        # --------------------------------------------------

        postgres_test_cases = {
            "postgres__check_database_connection": {},

            "postgres__get_monthly_sales": {},

            "postgres__get_revenue_comparison": {
                "from_month": "2026-09",
                "to_month": "2026-10",
            },

            "postgres__get_payment_failure_analysis": {
                "month": "2026-10",
            },

            "postgres__get_product_revenue_analysis": {
                "from_month": "2026-09",
                "to_month": "2026-10",
            },

            "postgres__get_regional_revenue_analysis": {
                "from_month": "2026-09",
                "to_month": "2026-10",
            },

            "postgres__get_unresolved_payment_complaints": {},

            "postgres__get_complaint_summary": {},
        }

        await run_tests(
            tools,
            postgres_test_cases,
            "PostgreSQL tool testing",
        )

        # --------------------------------------------------
        # 4. STRIPE MOCK TESTS
        # --------------------------------------------------

        stripe_test_cases = {
            "stripe_mock__get_payment_records": {
                "limit": 5,
            },

            "stripe_mock__get_payment_details": {
                "payment_id": 1,
            },

            "stripe_mock__get_payment_summary": {},

            "stripe_mock__get_payment_failure_analysis": {},

            "stripe_mock__get_support_tickets": {
                "limit": 5,
            },

            "stripe_mock__get_payment_related_complaints": {
                "limit": 5,
            },

            "stripe_mock__get_payment_issue_overview": {},
        }

        await run_tests(
            tools,
            stripe_test_cases,
            "Stripe Mock tool testing",
        )

        # --------------------------------------------------
        # 5. GITHUB READ-ONLY TESTS
        # --------------------------------------------------

        github_test_cases = {
            "github__get_me": {},

            "github__list_branches": {
                "owner": "ruchithahc15-rgb",
                "repo": "NEXUS-AI",
                "perPage": 5,
            },

            "github__list_commits": {
                "owner": "ruchithahc15-rgb",
                "repo": "NEXUS-AI",
                "perPage": 5,
            },

            "github__get_file_contents": {
                "owner": "ruchithahc15-rgb",
                "repo": "NEXUS-AI",
                "path": "README.md",
            },

            "github__list_releases": {
                "owner": "ruchithahc15-rgb",
                "repo": "NEXUS-AI",
                "perPage": 5,
            },

            "github__list_tags": {
                "owner": "ruchithahc15-rgb",
                "repo": "NEXUS-AI",
                "perPage": 5,
            },

            "github__list_repository_collaborators": {
                "owner": "ruchithahc15-rgb",
                "repo": "NEXUS-AI",
                "perPage": 5,
            },

            "github__get_teams": {},

            "github__search_code": {
                "query": "NEXUS repo:ruchithahc15-rgb/NEXUS-AI",
            },

            "github__search_commits": {
                "query": "NEXUS repo:ruchithahc15-rgb/NEXUS-AI",
            },

            "github__search_repositories": {
                "query": "NEXUS-AI user:ruchithahc15-rgb",
            },
        }

        await run_tests(
            tools,
            github_test_cases,
            "GitHub read-only testing",
        )

        # --------------------------------------------------
        # 6. SLACK READ-ONLY TESTS
        # --------------------------------------------------

        slack_test_cases = {
            "slack__slack_search_channels": {
                "keywords": ["nexus"],
                "natural_language_query": "Find NEXUS project channels",
                "limit": 10,
            },

            "slack__slack_search_users": {
                "keywords": ["nexus"],
                "natural_language_query": "Find users in the workspace",
                "limit": 10,
            },

            "slack__slack_list_user_channels": {
                "types": "public_channel,private_channel",
                "limit": 20,
                "format": "full",
            },

            "slack__slack_read_channel": {
                "channel_id": "C0CMZNLMV7W",
                "limit": 5,
            },

            "slack__slack_search_public": {
                "keywords": ["NEXUS"],
                "natural_language_query": "Find messages about NEXUS",
                "limit": 5,
            },

            "slack__slack_read_user_profile": {},

            "slack__slack_list_channel_members": {
                "channel_id": "C0CMZNLMV7W",
                "limit": 10,
                "response_format": "concise",
            },

            "slack__slack_search_emojis": {
                "query": "nexus",
            },
        }

        await run_tests(
            tools,
            slack_test_cases,
            "Slack read-only testing",
        )

        # --------------------------------------------------
        # 7. JIRA READ-ONLY TESTS
        # --------------------------------------------------

        print_jira_tool_details(tools)

        jira_test_cases = {
            "jira__getAccessibleAtlassianResources": {},

            "jira__atlassianUserInfo": {},

            "jira__discover": {
                "query": "search Jira issues using JQL",
            },
            "jira__searchJiraIssuesUsingJql": {
                "cloudId": "03ef35e1-179c-48b9-93d6-1483d1fc3abb",
                "jql": "project = SCRUM ORDER BY created DESC",
                "maxResults": 5,
                "fields": ["summary", "status", "issuetype", "priority"],
            },
        }

        await run_tests(
            tools,
            jira_test_cases,
            "Jira read-only testing",
        )

        # --------------------------------------------------
        # 8. COMPLETION
        # --------------------------------------------------

        print("\n" + "=" * 60, flush=True)
        print("MCP TOOL ADAPTER TESTING COMPLETED", flush=True)
        print("=" * 60, flush=True)

    except Exception as error:
        print(
            f"\nERROR: {type(error).__name__}: {error}",
            flush=True,
        )
        raise

    finally:
        await manager.disconnect()
        print("\nMCP connections closed.", flush=True)


if __name__ == "__main__":
    asyncio.run(main())
