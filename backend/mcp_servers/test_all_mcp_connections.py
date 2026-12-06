import asyncio

from backend.mcp_servers.client_manager import MCPClientManager


async def main():
    manager = MCPClientManager()

    connections = [
        ("PostgreSQL", manager.connect_postgres),
        ("GitHub", manager.connect_github),
        ("Slack", manager.connect_slack),
        ("Jira", manager.connect_jira),
        ("Mock Stripe", manager.connect_stripe_mock),
    ]

    try:
        print("\nConnecting to all NEXUS-AI MCP servers...\n")

        for name, connect in connections:
            try:
                await connect()
                print(f"CONNECTED: {name}")

            except Exception as error:
                print(f"FAILED: {name} - {error}")

        print("\n========== MCP TOOL DISCOVERY ==========\n")

        for server_name in [
            "postgres",
            "github",
            "slack",
            "jira",
            "stripe_mock",
        ]:
            if server_name in manager.sessions:
                tools = await manager.list_tools(server_name)

                print(f"\n{server_name.upper()}: {len(tools)} tools")

                for tool in tools:
                    print(f"  - {tool.name}")

        print("\nMCP integration test completed!")

    finally:
        await manager.disconnect()
        print("\nAll MCP connections closed.")


if __name__ == "__main__":
    asyncio.run(main())