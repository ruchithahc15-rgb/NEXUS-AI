
import sys
from pathlib import Path
from contextlib import AsyncExitStack

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client


class MCPClientManager:

    def __init__(self):
        self.exit_stack = AsyncExitStack()
        self.sessions = {}

    async def connect_postgres(self):
        """Connect to the PostgreSQL MCP server."""

        project_root = Path(__file__).resolve().parents[2]

        server_params = StdioServerParameters(
            command=sys.executable,
            args=["-m", "backend.mcp_servers.postgres_server"],
            cwd=str(project_root)
        )

        read, write = await self.exit_stack.enter_async_context(
            stdio_client(server_params)
        )

        session = await self.exit_stack.enter_async_context(
            ClientSession(read, write)
        )

        await session.initialize()

        self.sessions["postgres"] = session

        return session

    async def list_tools(self, server_name="postgres"):
        """Discover tools exposed by an MCP server."""

        session = self.sessions.get(server_name)

        if session is None:
            raise RuntimeError("MCP server is not connected.")

        response = await session.list_tools()

        return response.tools

    async def call_tool(
        self,
        tool_name,
        arguments=None,
        server_name="postgres"
    ):
        """Execute a tool through the MCP server."""

        session = self.sessions.get(server_name)

        if session is None:
            raise RuntimeError("MCP server is not connected.")

        result = await session.call_tool(
            tool_name,
            arguments or {}
        )

        if result.is_error:
            raise RuntimeError(
                f"MCP tool execution failed: {tool_name}"
            )

        return result

    async def disconnect(self):
        """Close all MCP connections safely."""

        await self.exit_stack.aclose()
        self.sessions.clear()



    async def connect_github(self):
        """Connect to the official GitHub MCP server through Docker."""

        project_root = Path(__file__).resolve().parents[2]

        env_file = project_root / ".env.github"

        if not env_file.is_file():
            raise FileNotFoundError(
                f"GitHub environment file not found: {env_file}"
            )

        server_params = StdioServerParameters(
            command="/usr/bin/docker",
            args=[
                "run",
                "-i",
                "--rm",
                "--env-file",
                str(env_file),
                "ghcr.io/github/github-mcp-server",
            ],
            cwd=str(project_root),
        )

        read, write = await self.exit_stack.enter_async_context(
            stdio_client(server_params)
        )

        session = await self.exit_stack.enter_async_context(
            ClientSession(read, write)
        )

        await session.initialize()

        self.sessions["github"] = session

        return session
