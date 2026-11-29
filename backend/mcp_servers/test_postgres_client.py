
import asyncio
import sys
from pathlib import Path

from mcp import ClientSession
from mcp.client.stdio import stdio_client, StdioServerParameters


async def main():
    project_root = Path(__file__).resolve().parents[2]

    server_params = StdioServerParameters(
        command=sys.executable,
        args=["-m", "backend.mcp_servers.postgres_server"],
        cwd=str(project_root)
    )

    test_cases = [
        ("check_database_connection", {}),
        ("get_monthly_sales", {}),
        ("get_revenue_comparison", {
            "from_month": "2026-09",
            "to_month": "2026-10"
        }),
        ("get_payment_failure_analysis", {
            "month": "2026-10"
        }),
        ("get_product_revenue_analysis", {
            "from_month": "2026-09",
            "to_month": "2026-10"
        }),
        ("get_regional_revenue_analysis", {
            "from_month": "2026-09",
            "to_month": "2026-10"
        }),
        ("get_unresolved_payment_complaints", {}),
        ("get_complaint_summary", {}),

        ("get_revenue_comparison", {
            "from_month": "2026-13",
            "to_month": "2026-10"
        }),
        ("get_payment_failure_analysis", {
            "month": "invalid"
        }),
        ("get_product_revenue_analysis", {
            "from_month": "2026-10",
            "to_month": "2026-09"
        }),
    ]

    async with stdio_client(
        server_params,
        errlog=sys.stderr
    ) as (read, write):

        async with ClientSession(read, write) as session:
            await session.initialize()

            print("\nConnected to NEXUS PostgreSQL MCP Server!")

            tools = await session.list_tools()

            print("\nAvailable MCP Tools:")
            for tool in tools.tools:
                print(f"- {tool.name}: {tool.description}")

            print("\nTesting all PostgreSQL MCP tools...")

            for tool_name, arguments in test_cases:
                print(f"\n--- Testing: {tool_name} ---")

                try:
                    result = await session.call_tool(
                        tool_name,
                        arguments=arguments
                    )

                    if result.is_error:
                        print("FAILED: Tool returned an error.")
                    else:
                        print("SUCCESS: Tool executed.")

                    for content in result.content:
                        if hasattr(content, "text"):
                            output = content.text
                            print(output[:600])

                            if len(output) > 600:
                                print("... Output truncated for display.")

                except Exception as error:
                    print(f"FAILED: {error}")


if __name__ == "__main__":
    asyncio.run(main())
