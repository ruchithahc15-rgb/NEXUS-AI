import asyncio
import base64
import hashlib
import os
import secrets
import shutil
import sys
import webbrowser
import subprocess
from pathlib import Path
from contextlib import AsyncExitStack
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlparse

import httpx
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.client.auth import AuthorizationCodeResult, OAuthClientProvider, TokenStorage
from mcp.shared.auth import OAuthClientInformationFull, OAuthClientMetadata, OAuthToken
from pydantic import AnyUrl
import httpx2
from mcp.client.streamable_http import streamable_http_client


class InMemoryOAuthStorage(TokenStorage):
    """In-memory OAuth storage for the initial Jira integration."""

    def __init__(self):
        self.tokens = None
        self.client_info = None

    async def get_tokens(self) -> OAuthToken | None:
        return self.tokens

    async def set_tokens(self, tokens: OAuthToken) -> None:
        self.tokens = tokens

    async def get_client_info(self) -> OAuthClientInformationFull | None:
        return self.client_info

    async def set_client_info(self, client_info: OAuthClientInformationFull) -> None:
        self.client_info = client_info


class MCPClientManager:

    def __init__(self):
        self.exit_stack = AsyncExitStack()
        self.sessions = {}
        self._slack_access_token = None
        self._jira_oauth_storage = InMemoryOAuthStorage()
        self._jira_oauth_provider = None
        self._stripe_oauth_storage = InMemoryOAuthStorage()
        self._stripe_oauth_provider = None
        
    @staticmethod
    def _read_env_file(env_file, key):
        if not env_file.is_file():
            return None

        for line in env_file.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            name, raw_value = line.split("=", 1)
            if name.strip() == key:
                return raw_value.strip().strip('"').strip("'")
        return None

    @classmethod
    def _read_project_env(cls, project_root, key):
        """Read a value from the process environment or the project's .env."""
        value = os.getenv(key)
        if value:
            return value
        return cls._read_env_file(project_root / ".env", key)

    _ALLOWED_SUBPROCESS_OS_ENV_KEYS = (
        "PATH",
        "PATHEXT",
        "SYSTEMROOT",
        "WINDIR",
        "COMSPEC",
        "TEMP",
        "TMP",
        "HOME",
        "USERPROFILE",
        "PYTHONPATH",
        "PYTHONUNBUFFERED",
        "PYTHONIOENCODING",
        "LANG",
        "LC_ALL",
        "NEXUS_ENV",
        "NEXUS_DB_HOST",
        "NEXUS_DB_PORT",
        "NEXUS_DB_NAME",
    )

    @classmethod
    def _build_mcp_subprocess_env(
        cls,
        project_root: Path,
        *,
        scope_token: str | None = None,
        customer_scoped: bool = False,
    ) -> dict[str, str]:
        """Construct a minimal allowlisted environment for local MCP subprocesses.

        Excludes parent secrets such as NEXUS_DB_PASSWORD, NEXUS_SESSION_SECRET,
        LLM provider keys, and third-party tokens.
        """
        env: dict[str, str] = {}
        for key in cls._ALLOWED_SUBPROCESS_OS_ENV_KEYS:
            value = cls._read_project_env(project_root, key)
            if value:
                env[key] = value

        if customer_scoped:
            if not isinstance(scope_token, str) or not scope_token.strip():
                raise PermissionError("Customer-scoped MCP connection requires a valid scope_token.")
            scope_secret = cls._read_project_env(project_root, "NEXUS_MCP_SCOPE_SECRET")
            if not scope_secret or len(scope_secret.strip()) < 32:
                raise RuntimeError("NEXUS_MCP_SCOPE_SECRET is not configured for customer-scoped MCP.")
            customer_db_password = cls._read_project_env(project_root, "NEXUS_CUSTOMER_MCP_DB_PASSWORD")
            if not customer_db_password:
                raise RuntimeError("NEXUS_CUSTOMER_MCP_DB_PASSWORD is not configured.")
            customer_db_username = (
                cls._read_project_env(project_root, "NEXUS_CUSTOMER_MCP_DB_USERNAME")
                or "nexus_customer_reader"
            )
            env["NEXUS_MCP_MODE"] = "customer"
            env["NEXUS_MCP_SCOPE_TOKEN"] = scope_token.strip()
            env["NEXUS_MCP_SCOPE_SECRET"] = scope_secret.strip()
            env["NEXUS_CUSTOMER_MCP_DB_USERNAME"] = customer_db_username
            env["NEXUS_CUSTOMER_MCP_DB_PASSWORD"] = customer_db_password
            return env

        # Admin / default read-only MCP path.
        env["NEXUS_MCP_MODE"] = "admin"
        mcp_db_password = cls._read_project_env(project_root, "NEXUS_MCP_DB_PASSWORD")
        if mcp_db_password:
            env["NEXUS_MCP_DB_PASSWORD"] = mcp_db_password
        if scope_token and scope_token.strip():
            env["NEXUS_MCP_SCOPE_TOKEN"] = scope_token.strip()
            scope_secret = cls._read_project_env(project_root, "NEXUS_MCP_SCOPE_SECRET")
            if scope_secret:
                env["NEXUS_MCP_SCOPE_SECRET"] = scope_secret.strip()
        return env

    async def connect_postgres(
        self,
        *,
        scope_token: str | None = None,
        customer_scoped: bool = False,
    ):
        """Connect to the PostgreSQL MCP server."""

        project_root = Path(__file__).resolve().parents[2]
        subprocess_env = self._build_mcp_subprocess_env(
            project_root,
            scope_token=scope_token,
            customer_scoped=customer_scoped,
        )

        server_params = StdioServerParameters(
            command=sys.executable,
            args=["-m", "backend.mcp_servers.postgres_server"],
            env=subprocess_env,
            cwd=str(project_root),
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
            raise RuntimeError(f"MCP server '{server_name}' is not connected.")

        response = await session.list_tools()
        return response.tools

    async def call_tool(self, tool_name, arguments=None, server_name="postgres"):
        """Execute a tool through the MCP server."""

        session = self.sessions.get(server_name)
        if session is None:
            raise RuntimeError(f"MCP server '{server_name}' is not connected.")

        result = await session.call_tool(tool_name, arguments or {})
        if result.is_error:
            raise RuntimeError(
                f"MCP tool execution failed: {tool_name}\n"
                f"Atlassian response: {result}"
            )

        return result

    async def _authorize_slack(self, project_root):
        """Run Slack's user OAuth flow and return its user access token."""
        client_id = self._read_project_env(project_root, "SLACK_CLIENT_ID")
        client_secret = self._read_project_env(project_root, "SLACK_CLIENT_SECRET")

        if not client_id or not client_secret:
            raise RuntimeError(
                "SLACK_CLIENT_ID and SLACK_CLIENT_SECRET must be set in the "
                "project .env file."
            )

        redirect_uri = "http://localhost:8765/slack/callback"
        scopes = self._read_project_env(project_root, "SLACK_USER_SCOPES")
        if not scopes:
            scopes = (
                "channels:history,channels:read,"
                "search:read.public,search:read.users,users:read"
            )

        state = secrets.token_urlsafe(24)
        verifier = secrets.token_urlsafe(48)
        challenge = base64.urlsafe_b64encode(
            hashlib.sha256(verifier.encode("ascii")).digest()
        ).rstrip(b"=").decode("ascii")

        callback_result = asyncio.get_running_loop().create_future()

        async def handle_callback(reader, writer):
            try:
                request_line = await asyncio.wait_for(reader.readline(), timeout=15)
                parts = request_line.decode("ascii", errors="replace").split()
                if len(parts) < 2:
                    raise RuntimeError("Invalid OAuth callback request.")

                request_path = urlparse(parts[1])
                params = parse_qs(request_path.query)

                if request_path.path != "/slack/callback":
                    status = "404 Not Found"
                    message = "Unknown callback path."
                elif params.get("state", [None])[0] != state:
                    raise RuntimeError("Slack OAuth state validation failed.")
                elif params.get("error"):
                    raise RuntimeError(
                        "Slack authorization failed: "
                        + params["error"][0]
                    )
                elif not params.get("code"):
                    raise RuntimeError("Slack did not return an authorization code.")
                else:
                    if not callback_result.done():
                        callback_result.set_result(params["code"][0])
                    status = "200 OK"
                    message = (
                        "Slack authorization successful. You can close this tab "
                        "and return to NEXUS AI."
                    )

                body = message.encode("utf-8")
                writer.write(
                    (
                        f"HTTP/1.1 {status}\r\n"
                        "Content-Type: text/plain; charset=utf-8\r\n"
                        f"Content-Length: {len(body)}\r\n"
                        "Connection: close\r\n\r\n"
                    ).encode("ascii")
                    + body
                )
                await writer.drain()
            except Exception as exc:
                if not callback_result.done():
                    callback_result.set_exception(exc)
                body = b"Slack authorization failed. Return to the NEXUS terminal."
                try:
                    writer.write(
                        (
                            "HTTP/1.1 400 Bad Request\r\n"
                            "Content-Type: text/plain\r\n"
                            f"Content-Length: {len(body)}\r\n"
                            "Connection: close\r\n\r\n"
                        ).encode("ascii")
                        + body
                    )
                    await writer.drain()
                except Exception:
                    pass
            finally:
                writer.close()
                try:
                    await writer.wait_closed()
                except Exception:
                    pass

        try:
            server = await asyncio.start_server(
                handle_callback, host="127.0.0.1", port=8765
            )
        except OSError as exc:
            raise RuntimeError(
                "Could not start the Slack OAuth callback on localhost:8765. "
                "Close the application using that port and retry."
            ) from exc

        authorize_url = "https://slack.com/oauth/v2_user/authorize?" + urlencode(
            {
                "client_id": client_id,
                "scope": scopes,
                "redirect_uri": redirect_uri,
                "state": state,
                "code_challenge": challenge,
                "code_challenge_method": "S256",
            }
        )

        print("\nOpening Slack authorization in your browser...")
        print("If it does not open, visit this URL:\n" + authorize_url + "\n")
        webbrowser.open(authorize_url)

        try:
            async with server:
                code = await asyncio.wait_for(callback_result, timeout=300)
        except asyncio.TimeoutError as exc:
            raise RuntimeError(
                "Slack authorization timed out after 5 minutes. Please retry."
            ) from exc
        finally:
            server.close()
            await server.wait_closed()

        async with httpx.AsyncClient(timeout=30) as client:
            response = await client.post(
                "https://slack.com/api/oauth.v2.user.access",
                data={
                    "client_id": client_id,
                    "client_secret": client_secret,
                    "code": code,
                    "redirect_uri": redirect_uri,
                    "code_verifier": verifier,
                },
                headers={"Content-Type": "application/x-www-form-urlencoded"},
            )

        response.raise_for_status()
        token_data = response.json()

        if not token_data.get("ok"):
            raise RuntimeError(
                "Slack token exchange failed: "
                + str(token_data.get("error", "unknown_error"))
            )

        access_token = token_data.get("authed_user", {}).get("access_token")
        if not access_token:
            access_token = token_data.get("access_token")

        if not access_token:
            raise RuntimeError(
                "Slack OAuth succeeded but the response contained no access token."
            )

        return access_token

    async def connect_slack(self):
        """Connect to Slack's official hosted MCP server using Slack OAuth."""
        project_root = Path(__file__).resolve().parents[2]

        if self._slack_access_token is None:
            self._slack_access_token = await self._authorize_slack(project_root)

        http_client = await self.exit_stack.enter_async_context(
            httpx2.AsyncClient(
                headers={
                    "Authorization": f"Bearer {self._slack_access_token}"
                },
                timeout=httpx2.Timeout(30, read=300),
            )
        )

        read, write = await self.exit_stack.enter_async_context(
            streamable_http_client(
                "https://mcp.slack.com/mcp",
                http_client=http_client,
            )
        )

        session = await self.exit_stack.enter_async_context(
            ClientSession(read, write)
        )

        await session.initialize()
        self.sessions["slack"] = session
        return session

    async def connect_github(self):
        """Connect to the official GitHub MCP server through WSL Docker."""

        project_root = Path(__file__).resolve().parents[2]
        env_file = project_root / ".env.github"

        if not env_file.is_file():
            raise FileNotFoundError(
                f"GitHub environment file not found: {env_file}"
            )

        env_file_wsl = "/mnt/c/Users/ruchi/OneDrive/Desktop/NEXUS-AI/.env.github"

        native_docker = shutil.which("docker.exe") or shutil.which("docker")
        if native_docker:
            docker_command = native_docker
            docker_env_file = str(env_file)
            docker_prefix: list[str] = []
        else:
            docker_command = "wsl.exe"
            docker_env_file = env_file_wsl
            docker_prefix = ["-d", "Ubuntu", "--", "docker"]

        # Validate the selected Docker bridge before opening the MCP stdio
        # stream. WSL can return Windows diagnostics as UTF-16LE on stdout;
        # that output is not MCP JSON-RPC.
        try:
            preflight = subprocess.run(
                [docker_command, *docker_prefix, "version"],
                cwd=str(project_root),
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                timeout=30,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as error:
            raise RuntimeError(
                "GitHub MCP Docker preflight could not start WSL. "
                "Restore Ubuntu WSL/Docker availability and retry."
            ) from error

        if preflight.returncode != 0:
            diagnostic = preflight.stdout + preflight.stderr
            diagnostic_text = diagnostic.decode("utf-8", errors="replace")
            if "\x00" in diagnostic_text and len(diagnostic) % 2 == 0:
                diagnostic_text = diagnostic.decode("utf-16le", errors="replace")
            diagnostic_text = diagnostic_text.lower()
            if "logon session" in diagnostic_text:
                reason = "the WSL logon session is unavailable"
            elif "docker" in diagnostic_text:
                reason = "Docker is unavailable inside Ubuntu WSL"
            else:
                reason = "the WSL/Docker preflight failed"
            raise RuntimeError(
                f"GitHub MCP Docker preflight failed: {reason}. "
                "Restore Ubuntu WSL/Docker availability and retry."
            )

        token = self._read_env_file(env_file, "GITHUB_PERSONAL_ACCESS_TOKEN")
        if not token:
            raise RuntimeError(
                "GitHub MCP authentication preflight failed: "
                "GITHUB_PERSONAL_ACCESS_TOKEN is missing from .env.github."
            )
        try:
            async with httpx.AsyncClient(timeout=30) as client:
                response = await client.get(
                    "https://api.github.com/user",
                    headers={
                        "Accept": "application/vnd.github+json",
                        "Authorization": f"Bearer {token}",
                        "X-GitHub-Api-Version": "2022-11-28",
                    },
                )
        except httpx.HTTPError as error:
            raise RuntimeError(
                "GitHub MCP authentication preflight could not reach GitHub."
            ) from error

        if response.status_code == 401:
            raise RuntimeError(
                "GitHub MCP authentication preflight failed: GitHub rejected "
                "the configured token (HTTP 401 Bad credentials)."
            )
        if response.status_code >= 400:
            raise RuntimeError(
                "GitHub MCP authentication preflight failed with HTTP "
                f"{response.status_code}."
            )

        server_params = StdioServerParameters(
            command=docker_command,
            args=[
                *docker_prefix,
                "run",
                "-i",
                "--rm",
                "--env-file",
                docker_env_file,
                "ghcr.io/github/github-mcp-server:latest",
            ],
            cwd=str(project_root),
        )

        read, write = await self.exit_stack.enter_async_context(
            stdio_client(server_params, errlog=sys.stderr)
        )

        session = await self.exit_stack.enter_async_context(
            ClientSession(read, write)
        )

        await session.initialize()
        self.sessions["github"] = session
        return session

    async def connect_jira(self):
        """Connect to Atlassian Rovo MCP using OAuth 2.1 + PKCE + DCR."""
        server_url = "https://mcp.atlassian.com/v2/mcp"
        redirect_uri = "http://127.0.0.1:8766/jira/callback"
        callback_result = asyncio.get_running_loop().create_future()

        async def handle_callback(reader, writer):
            try:
                request_line = await asyncio.wait_for(reader.readline(), timeout=20)
                parts = request_line.decode("ascii", errors="replace").split()
                if len(parts) < 2:
                    raise RuntimeError("Invalid Jira OAuth callback request.")

                parsed = urlparse(parts[1])
                params = parse_qs(parsed.query)

                if parsed.path != "/jira/callback":
                    status, message = "404 Not Found", "Unknown callback path."
                elif params.get("error"):
                    raise RuntimeError(
                        "Atlassian authorization failed: " + params["error"][0]
                    )
                elif not params.get("code"):
                    raise RuntimeError("Atlassian did not return an authorization code.")
                else:
                    if not callback_result.done():
                        callback_result.set_result(
                            AuthorizationCodeResult(
                                code=params["code"][0],
                                state=params.get("state", [None])[0],
                                iss=params.get("iss", [None])[0],
                            )
                        )
                    status, message = (
                        "200 OK",
                        "Jira authorization successful. You can close this tab "
                        "and return to NEXUS AI.",
                    )

                body = message.encode("utf-8")
                writer.write(
                    (
                        f"HTTP/1.1 {status}\\r\\n"
                        "Content-Type: text/plain; charset=utf-8\\r\\n"
                        f"Content-Length: {len(body)}\\r\\n"
                        "Connection: close\\r\\n\\r\\n"
                    ).encode("ascii") + body
                )
                await writer.drain()
            except Exception as exc:
                if not callback_result.done():
                    callback_result.set_exception(exc)
                body = b"Jira authorization failed. Return to the NEXUS terminal."
                try:
                    writer.write(
                        (
                            "HTTP/1.1 400 Bad Request\\r\\n"
                            "Content-Type: text/plain\\r\\n"
                            f"Content-Length: {len(body)}\\r\\n"
                            "Connection: close\\r\\n\\r\\n"
                        ).encode("ascii") + body
                    )
                    await writer.drain()
                except Exception:
                    pass
            finally:
                writer.close()
                try:
                    await writer.wait_closed()
                except Exception:
                    pass

        async def redirect_handler(authorization_url: str):
            print("\\nOpening Atlassian authorization in your browser...")
            print("If it does not open, visit this URL:\\n" + authorization_url + "\\n")
            webbrowser.open(authorization_url)

        async def callback_handler() -> AuthorizationCodeResult:
            return await asyncio.wait_for(callback_result, timeout=300)

        try:
            callback_server = await asyncio.start_server(
                handle_callback, host="127.0.0.1", port=8766
            )
        except OSError as exc:
            raise RuntimeError(
                "Could not start the Jira OAuth callback on localhost:8766. "
                "Close the application using that port and retry."
            ) from exc

        try:
            oauth_provider = OAuthClientProvider(
                server_url=server_url,
                client_metadata=OAuthClientMetadata(
                    client_name="NEXUS AI",
                    redirect_uris=[AnyUrl(redirect_uri)],
                    grant_types=["authorization_code", "refresh_token"],
                    response_types=["code"],
                    scope="read:jira-work read:jira-user offline_access",
                ),
                storage=self._jira_oauth_storage,
                redirect_handler=redirect_handler,
                callback_handler=callback_handler,
            )
            self._jira_oauth_provider = oauth_provider

            jira_http_client = await self.exit_stack.enter_async_context(
                httpx2.AsyncClient(
                    auth=oauth_provider,
                    timeout=httpx2.Timeout(30, read=300),
                )
            )

            read, write = await self.exit_stack.enter_async_context(
                streamable_http_client(server_url, http_client=jira_http_client)
            )
            session = await self.exit_stack.enter_async_context(
                ClientSession(read, write)
            )
            await session.initialize()
            self.sessions["jira"] = session
            return session
        finally:
            callback_server.close()
            await callback_server.wait_closed()


    async def connect_stripe_mock(
        self,
        *,
        scope_token: str | None = None,
        customer_scoped: bool = False,
    ):
        """Connect to the local NEXUS Mock Stripe MCP server."""

        project_root = Path(__file__).resolve().parents[2]
        subprocess_env = self._build_mcp_subprocess_env(
            project_root,
            scope_token=scope_token,
            customer_scoped=customer_scoped,
        )

        server_params = StdioServerParameters(
            command=sys.executable,
            args=[
                "-m",
                "backend.mcp_servers.stripe_mock_server"
            ],
            env=subprocess_env,
            cwd=str(project_root),
        )

        read, write = await self.exit_stack.enter_async_context(
            stdio_client(server_params)
        )

        session = await self.exit_stack.enter_async_context(
            ClientSession(read, write)
        )

        await session.initialize()

        self.sessions["stripe_mock"] = session

        return session


    async def disconnect(self):
        """Close all MCP connections safely."""
        await self.exit_stack.aclose()
        self.sessions.clear()
