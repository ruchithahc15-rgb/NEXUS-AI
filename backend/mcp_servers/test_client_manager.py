
import asyncio

from backend.mcp_servers.client_manager import MCPClientManager


async def main():

    manager = MCPClientManager()

    try:
        # Connect to PostgreSQL MCP server
        await manager.connect_postgres()
        print("\nConnected to PostgreSQL MCP Server!")

        # Discover available tools
        tools = await manager.list_tools()

        print(f"\nDiscovered {len(tools)} tools:")

        for tool in tools:
            print(f"- {tool.name}")

        # Execute a tool
        print("\nTesting database connection tool...")

        result = await manager.call_tool(
            "check_database_connection"
        )

        for item in result.content:
            if hasattr(item, "text"):
                print(item.text)

        print("\nMCP Client Manager test completed!")

    finally:
        await manager.disconnect()
        print("\nMCP connections closed.")


if __name__ == "__main__":
    asyncio.run(main())
