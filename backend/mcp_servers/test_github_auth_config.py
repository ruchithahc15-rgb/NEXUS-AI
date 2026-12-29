from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from backend.mcp_servers.client_manager import MCPClientManager


class _AsyncContext:
    def __init__(self, value):
        self.value = value

    async def __aenter__(self):
        return self.value

    async def __aexit__(self, exc_type, exc, traceback):
        return False


@pytest.mark.anyio
async def test_github_launcher_passes_env_file_without_exposing_token():
    manager = MCPClientManager()
    fake_session = SimpleNamespace(initialize=AsyncMock())
    stdio = MagicMock(return_value=_AsyncContext((object(), object())))
    session_context = _AsyncContext(fake_session)
    preflight = SimpleNamespace(returncode=0, stdout=b"", stderr=b"")
    github_response = SimpleNamespace(status_code=200)
    github_client = SimpleNamespace(get=AsyncMock(return_value=github_response))

    with (
        patch.object(__import__("pathlib").Path, "is_file", return_value=True),
        patch.object(MCPClientManager, "_read_env_file", return_value="github_pat_test"),
        patch("backend.mcp_servers.client_manager.subprocess.run", return_value=preflight),
        patch("backend.mcp_servers.client_manager.stdio_client", stdio),
        patch("backend.mcp_servers.client_manager.ClientSession", return_value=session_context),
        patch("backend.mcp_servers.client_manager.httpx.AsyncClient", return_value=_AsyncContext(github_client)),
    ):
        try:
            await manager.connect_github()
        finally:
            await manager.disconnect()

    server_params = stdio.call_args.args[0]
    assert server_params.command == "wsl.exe"
    assert server_params.args[:4] == ["-d", "Ubuntu", "--", "docker"]
    assert "--env-file" in server_params.args
    env_index = server_params.args.index("--env-file")
    assert server_params.args[env_index + 1].endswith("/.env.github")
    assert "GITHUB_PERSONAL_ACCESS_TOKEN" not in server_params.args
    fake_session.initialize.assert_awaited_once()
    github_client.get.assert_awaited_once()
    request_headers = github_client.get.call_args.kwargs["headers"]
    assert request_headers["Authorization"] == "Bearer github_pat_test"


@pytest.mark.anyio
async def test_github_launcher_uses_native_docker_when_available():
    manager = MCPClientManager()
    fake_session = SimpleNamespace(initialize=AsyncMock())
    stdio = MagicMock(return_value=_AsyncContext((object(), object())))
    session_context = _AsyncContext(fake_session)
    preflight = SimpleNamespace(returncode=0, stdout=b"", stderr=b"")
    github_client = SimpleNamespace(
        get=AsyncMock(return_value=SimpleNamespace(status_code=200))
    )

    with (
        patch.object(__import__("pathlib").Path, "is_file", return_value=True),
        patch.object(MCPClientManager, "_read_env_file", return_value="github_pat_test"),
        patch("backend.mcp_servers.client_manager.shutil.which", return_value="docker.exe"),
        patch("backend.mcp_servers.client_manager.subprocess.run", return_value=preflight),
        patch("backend.mcp_servers.client_manager.stdio_client", stdio),
        patch("backend.mcp_servers.client_manager.ClientSession", return_value=session_context),
        patch("backend.mcp_servers.client_manager.httpx.AsyncClient", return_value=_AsyncContext(github_client)),
    ):
        try:
            await manager.connect_github()
        finally:
            await manager.disconnect()

    server_params = stdio.call_args.args[0]
    assert server_params.command == "docker.exe"
    assert server_params.args[:2] == ["run", "-i"]
    assert "wsl.exe" not in server_params.args


@pytest.mark.anyio
async def test_github_launcher_reports_rejected_token_without_starting_mcp():
    manager = MCPClientManager()
    stdio = MagicMock()
    preflight = SimpleNamespace(returncode=0, stdout=b"", stderr=b"")
    github_response = SimpleNamespace(status_code=401)
    github_client = SimpleNamespace(get=AsyncMock(return_value=github_response))

    with (
        patch.object(__import__("pathlib").Path, "is_file", return_value=True),
        patch.object(MCPClientManager, "_read_env_file", return_value="github_pat_test"),
        patch("backend.mcp_servers.client_manager.subprocess.run", return_value=preflight),
        patch("backend.mcp_servers.client_manager.stdio_client", stdio),
        patch("backend.mcp_servers.client_manager.httpx.AsyncClient", return_value=_AsyncContext(github_client)),
    ):
        with pytest.raises(RuntimeError, match="HTTP 401 Bad credentials"):
            await manager.connect_github()

    stdio.assert_not_called()
    await manager.disconnect()


@pytest.mark.anyio
async def test_github_launcher_stops_before_stdio_on_wsl_logon_failure():
    manager = MCPClientManager()
    stdio = MagicMock()
    diagnostic = "A specified logon session does not exist.".encode("utf-16le")
    preflight = SimpleNamespace(returncode=0xFFFFFFFF, stdout=diagnostic, stderr=b"")

    with (
        patch.object(__import__("pathlib").Path, "is_file", return_value=True),
        patch("backend.mcp_servers.client_manager.subprocess.run", return_value=preflight),
        patch("backend.mcp_servers.client_manager.stdio_client", stdio),
    ):
        with pytest.raises(RuntimeError, match="WSL logon session is unavailable"):
            await manager.connect_github()

    stdio.assert_not_called()
    await manager.disconnect()
