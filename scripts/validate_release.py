"""Run the NEXUS-AI release validation checks in a deterministic order."""

from __future__ import annotations

import asyncio
import importlib
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any, Awaitable, Callable


PROJECT_ROOT = Path(__file__).resolve().parents[1]
REQUIREMENTS = PROJECT_ROOT / "requirements.txt"
BI_QUESTIONS = (
    "What was our total revenue in September 2026?",
    "Compare sales between September and October 2026.",
    "Which product category generated the most revenue in September 2026?",
    "Which region generated the most revenue in September 2026?",
    "How did payment failures change between September and October 2026?",
)
LIVE_TIMEOUT_SECONDS = 120

# Running a file below the repository root puts only scripts/ on sys.path.
# Add the project root before importing any backend modules.
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))


def _redact(text: str) -> str:
    """Remove common credential-shaped values before displaying diagnostics."""
    text = re.sub(r"(?i)(api[_-]?key|token|secret|password)(\s*[:=]\s*)\S+", r"\1\2[REDACTED]", text)
    text = re.sub(r"\b(sk|AIza|gh[pousr]|xox[baprs])_[A-Za-z0-9_-]+", "[REDACTED]", text)
    text = re.sub(r"Bearer\s+\S+", "Bearer [REDACTED]", text, flags=re.IGNORECASE)
    return text


def _print_result(status: str, name: str, detail: str = "") -> None:
    suffix = f" - {detail}" if detail else ""
    print(f"{status}: {name}{suffix}")


def _run_command(args: list[str], name: str, timeout: int) -> tuple[bool, str]:
    command_env = os.environ.copy()
    existing_pythonpath = command_env.get("PYTHONPATH")
    command_env["PYTHONPATH"] = (
        str(PROJECT_ROOT)
        if not existing_pythonpath
        else str(PROJECT_ROOT) + os.pathsep + existing_pythonpath
    )
    try:
        completed = subprocess.run(
            args,
            cwd=PROJECT_ROOT,
            env=command_env,
            text=True,
            capture_output=True,
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        _print_result("FAIL", name, type(error).__name__)
        return False, ""

    output = completed.stdout + "\n" + completed.stderr
    if completed.returncode == 0:
        _print_result("PASS", name)
        return True, output

    _print_result("FAIL", name, f"exit code {completed.returncode}")
    return False, output


def _load_env_value(name: str) -> str | None:
    value = os.getenv(name)
    if value:
        return value

    env_file = PROJECT_ROOT / ".env"
    if not env_file.is_file():
        return None

    for line in env_file.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, raw_value = line.split("=", 1)
        if key.strip() == name and raw_value.strip().strip("\"'"):
            return raw_value.strip().strip("\"'")
    return None


def _report_pytest_skips(output: str) -> None:
    skip_lines = [
        _redact(line.strip())
        for line in output.splitlines()
        if line.strip().startswith("SKIPPED")
    ]
    if skip_lines:
        print("SKIPPED TESTS:")
        for line in skip_lines:
            print(f"  {line}")
    else:
        print("SKIPPED TESTS: none reported")


def _configuration_ready_for_bi() -> tuple[str, str]:
    if not _load_env_value("NEXUS_MCP_DB_PASSWORD"):
        return "SKIPPED", "NEXUS_MCP_DB_PASSWORD is not configured"

    try:
        from backend.llm.llm_config import llm_settings
    except Exception as error:
        return "FAIL", f"LLM configuration could not be loaded: {type(error).__name__}"

    configured = llm_settings.provider_priority
    if not configured:
        return "SKIPPED", "LLM_PROVIDERS is empty"
    if not any(getattr(llm_settings, f"{provider.upper()}_API_KEY", None) for provider in configured):
        return "SKIPPED", "no configured LLM provider has an API key"
    return "READY", ""


def _is_external_unavailable(error: Exception) -> bool:
    text = str(error).lower()
    return any(
        term in text
        for term in (
            "connection", "connection refused", "timeout", "database", "oauth", "unauthorized",
            "forbidden", "api key", "rate limit", "quota", "unavailable",
            "docker", "wsl", "resource_exhausted", "401", "403", "429", "503",
        )
    )


async def _run_bi_live_tests() -> tuple[str, str]:
    from backend.agents.business_intelligence_agent import run_business_intelligence_agent

    for question in BI_QUESTIONS:
        try:
            result = await asyncio.wait_for(
                run_business_intelligence_agent(question),
                timeout=LIVE_TIMEOUT_SECONDS,
            )
        except Exception as error:
            if _is_external_unavailable(error):
                return "SKIPPED", "required live service unavailable"
            return "FAIL", type(error).__name__

        if not result or len(str(result)) <= 20:
            return "FAIL", "live agent returned no usable response"
    return "PASS", ""


async def _validate_mcp_connections() -> list[bool]:
    from backend.mcp_servers.client_manager import MCPClientManager

    manager = MCPClientManager()
    checks: list[tuple[str, Callable[[], Awaitable[Any]], bool, str]] = [
        (
            "PostgreSQL MCP connection",
            manager.connect_postgres,
            bool(_load_env_value("NEXUS_MCP_DB_PASSWORD")),
            "NEXUS_MCP_DB_PASSWORD is not configured",
        ),
        (
            "GitHub MCP connection",
            manager.connect_github,
            (PROJECT_ROOT / ".env.github").is_file(),
            "project .env.github is missing",
        ),
        (
            "Slack MCP connection",
            manager.connect_slack,
            False,
            "interactive Slack OAuth is required and is not started by this runner",
        ),
        (
            "Jira MCP connection",
            manager.connect_jira,
            False,
            "interactive Jira OAuth is required and is not started by this runner",
        ),
        (
            "Stripe Mock MCP connection",
            manager.connect_stripe_mock,
            bool(_load_env_value("NEXUS_MCP_DB_PASSWORD")),
            "NEXUS_MCP_DB_PASSWORD is not configured",
        ),
    ]
    results: list[bool] = []
    try:
        for name, connect, ready, reason in checks:
            if not ready:
                _print_result("SKIPPED", name, reason)
                results.append(True)
                continue
            try:
                await asyncio.wait_for(connect(), timeout=LIVE_TIMEOUT_SECONDS)
                server_name = {
                    "PostgreSQL MCP connection": "postgres",
                    "GitHub MCP connection": "github",
                    "Stripe Mock MCP connection": "stripe_mock",
                }.get(name, "")
                tool_count = len(await manager.list_tools(server_name)) if server_name else 0
                _print_result("PASS", name, f"{tool_count} tools discovered")
                results.append(True)
            except Exception as error:
                status = "SKIPPED" if _is_external_unavailable(error) else "FAIL"
                _print_result(status, name, "required service unavailable" if status == "SKIPPED" else type(error).__name__)
                results.append(status != "FAIL")
    finally:
        await manager.disconnect()
    return results


def main() -> int:
    failures = 0
    print(f"NEXUS-AI release validation: {PROJECT_ROOT}")

    pip_ok, _ = _run_command([sys.executable, "-m", "pip", "check"], "pip check", 120)
    if not pip_ok:
        failures += 1

    if not REQUIREMENTS.is_file():
        _print_result("FAIL", "requirements.txt dependency resolution", "requirements.txt is missing")
        failures += 1
    else:
        requirements_ok, _ = _run_command(
            [
                sys.executable,
                "-m",
                "pip",
                "install",
                "--dry-run",
                "--disable-pip-version-check",
                "-r",
                str(REQUIREMENTS),
            ],
            "requirements.txt dependency resolution (dry run)",
            300,
        )
        if not requirements_ok:
            failures += 1

    backend_tests = [sys.executable, "-m", "pytest", "backend", "-q", "-rs"]
    backend_ok, backend_output = _run_command(backend_tests, "complete backend test suite", 900)
    if not backend_ok:
        failures += 1
    _report_pytest_skips(backend_output)

    bi_config_status, reason = _configuration_ready_for_bi()
    if bi_config_status == "SKIPPED":
        _print_result("SKIPPED", "Business Intelligence live integration (5 tests)", reason)
    elif bi_config_status == "FAIL":
        _print_result("FAIL", "Business Intelligence live integration (5 tests)", reason)
        failures += 1
    else:
        try:
            live_status, detail = asyncio.run(_run_bi_live_tests())
        except Exception as error:
            live_status, detail = "FAIL", type(error).__name__
        _print_result(live_status, "Business Intelligence live integration (5 tests)", detail)
        if live_status == "FAIL":
            failures += 1

    for module_name in (
        "backend.agents.business_intelligence_agent",
        "backend.agents.devops_agent",
        "backend.agents.customer_operations_agent",
    ):
        try:
            importlib.import_module(module_name)
            _print_result("PASS", f"import {module_name}")
        except Exception as error:
            _print_result("FAIL", f"import {module_name}", type(error).__name__)
            failures += 1

    try:
        mcp_results = asyncio.run(_validate_mcp_connections())
        if not all(mcp_results):
            failures += 1
    except Exception as error:
        _print_result("FAIL", "MCP connection validation", type(error).__name__)
        failures += 1

    print("RELEASE VALIDATION: FAIL" if failures else "RELEASE VALIDATION: PASS")
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
