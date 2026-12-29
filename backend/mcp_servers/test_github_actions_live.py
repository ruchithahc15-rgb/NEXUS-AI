"""Read-only live verification for the GitHub Actions MCP integration.

This script intentionally connects only to GitHub. It discovers the tools and
schemas exposed by the running MCP server instead of assuming one server
version. It prints identifiers and counts only; tokens, responses, and log
contents are never printed.
"""

import asyncio
import json
import re
import sys
from pathlib import Path
from typing import Any

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from backend.agents.mcp_tool_adapter import load_agent_tools
from backend.mcp_servers.client_manager import MCPClientManager


PROJECT_ROOT = Path(__file__).resolve().parents[2]
MAX_RUNS_TO_INSPECT = 5


def _tool_fields(tool: Any) -> set[str]:
    schema = getattr(tool, "args_schema", None)
    fields = getattr(schema, "model_fields", None) or {}
    return set(fields)


def _required_fields(tool: Any) -> set[str]:
    schema = getattr(tool, "args_schema", None)
    fields = getattr(schema, "model_fields", None) or {}
    return {name for name, field in fields.items() if field.is_required()}


def _schema_summary(tool: Any) -> str:
    fields = sorted(_tool_fields(tool))
    required = sorted(_required_fields(tool))
    return f"fields={fields}; required={required}"


def _safe_category(error: Exception) -> str:
    text = str(error).lower()
    if "mcp" in type(error).__name__.lower():
        return "MCP connection/tool error"
    if any(term in text for term in ("preflight", "wsl", "logon session")):
        return "WSL/Docker connection error"
    if any(term in text for term in ("401", "403", "unauthorized", "forbidden", "permission")):
        return "permission/authentication error"
    if any(term in text for term in ("429", "rate limit", "quota", "500", "502", "503", "504", "timeout", "connection")):
        return "GitHub API/availability error"
    if "mcp tool" in text or "tool execution" in text:
        return "MCP tool error"
    return "unexpected invocation error"


def _json_value(value: Any) -> Any:
    if not isinstance(value, str):
        return value
    try:
        return json.loads(value)
    except (TypeError, ValueError):
        return value


def _walk_dicts(value: Any):
    value = _json_value(value)
    if isinstance(value, dict):
        yield value
        for child in value.values():
            yield from _walk_dicts(child)
    elif isinstance(value, list):
        for child in value:
            yield from _walk_dicts(child)


def _run_records(value: Any) -> list[dict[str, Any]]:
    records = []
    for item in _walk_dicts(value):
        if "conclusion" in item or "run_number" in item:
            if item not in records:
                records.append(item)
    return records


def _failed_runs(value: Any) -> list[dict[str, Any]]:
    result = []
    for item in _run_records(value):
        conclusion = str(item.get("conclusion", "")).lower()
        status = str(item.get("status", "")).lower()
        if conclusion == "failure" or status in {"failure", "failed"}:
            run_id = item.get("id", item.get("run_id"))
            if run_id is not None and all(
                str(existing.get("id", existing.get("run_id"))) != str(run_id)
                for existing in result
            ):
                result.append(item)
    return result


def _job_ids(value: Any) -> list[str]:
    ids: list[str] = []
    for item in _walk_dicts(value):
        if "started_at" not in item and "completed_at" not in item:
            continue
        job_id = item.get("id", item.get("job_id"))
        if job_id is not None and str(job_id) not in ids:
            ids.append(str(job_id))
    return ids


def _arguments_for(tool: Any, values: dict[str, Any]) -> dict[str, Any] | None:
    fields = _tool_fields(tool)
    required = _required_fields(tool)
    if not fields:
        return None
    args = {key: value for key, value in values.items() if key in fields}
    if not required.issubset(args):
        return None
    try:
        return tool.args_schema.model_validate(args).model_dump(exclude_none=True)
    except Exception:
        return None


async def _invoke(tool: Any | None, values: dict[str, Any], label: str):
    if tool is None:
        print(f"{label}: MISSING_TOOL")
        return False, None
    args = _arguments_for(tool, values)
    if args is None:
        print(f"{label}: INCOMPATIBLE_SCHEMA")
        return False, None
    try:
        result = await tool.ainvoke(args)
    except Exception as exc:
        print(f"{label}: FAILED ({_safe_category(exc)})")
        return False, None
    if result == "(empty result)" or result in ("", "{}", "[]"):
        print(f"{label}: EMPTY_RESULT")
        return True, result
    print(f"{label}: OK")
    return True, result


def _pick_tools(tools: list[Any]) -> dict[str, Any | None]:
    by_name = {getattr(tool, "name", ""): tool for tool in tools}

    def compatible(name: str, required: set[str]) -> Any | None:
        tool = by_name.get(name)
        return tool if tool is not None and required.issubset(_tool_fields(tool)) else None

    return {
        "actions_list": compatible("github__actions_list", {"method", "owner", "repo"}),
        "legacy_workflows": by_name.get("github__list_workflows"),
        "legacy_runs": by_name.get("github__list_workflow_runs"),
        "actions_get": compatible("github__actions_get", {"method", "owner", "repo", "resource_id"}),
        "legacy_run_get": by_name.get("github__get_workflow_run"),
        "legacy_job_list": by_name.get("github__list_workflow_jobs"),
        "job_logs": by_name.get("github__get_job_logs"),
    }


async def verify() -> int:
    manager = MCPClientManager()
    try:
        owner = manager._read_project_env(PROJECT_ROOT, "GITHUB_OWNER")
        repo = manager._read_project_env(PROJECT_ROOT, "GITHUB_REPO")
        if not owner or not repo:
            print("CONFIGURATION_ERROR: set GITHUB_OWNER and GITHUB_REPO in .env")
            return 2
        print(f"Repository: {owner}/{repo}")

        await manager.connect_github()
        raw_tools = await manager.list_tools("github")
        print(f"Registered GitHub tool count: {len(raw_tools)}")

        tools = await load_agent_tools(manager, ["github"])
        action_tools = [
            tool for tool in tools
            if any(term in tool.name for term in ("actions", "workflow", "job_logs"))
        ]
        print("Registered Actions tools:")
        for tool in action_tools:
            print(f"  - {tool.name}: {_schema_summary(tool)}")

        selected = _pick_tools(tools)
        actions_list = selected["actions_list"]
        if actions_list is not None:
            workflow_tool = actions_list
            workflow_args = {"method": "list_workflows", "owner": owner, "repo": repo}
            runs_tool = actions_list
            runs_args = {"method": "list_workflow_runs", "owner": owner, "repo": repo}
        else:
            workflow_tool = selected["legacy_workflows"]
            workflow_args = {"owner": owner, "repo": repo}
            runs_tool = selected["legacy_runs"]
            runs_args = {"owner": owner, "repo": repo}

        workflow_ok, _ = await _invoke(workflow_tool, workflow_args, "workflow discovery")
        if not workflow_ok:
            print("Workflow discovery could not be verified.")
            return 1

        runs_ok, runs = await _invoke(runs_tool, runs_args, "workflow runs")
        if not runs_ok:
            print("Workflow run retrieval could not be verified.")
            return 1
        run_records = _run_records(runs)
        failures = _failed_runs(runs)[:MAX_RUNS_TO_INSPECT]
        print(f"Workflow run records returned: {len(run_records)}")
        print(f"Failed runs identified: {len(failures)}")

        for index, run in enumerate(failures, start=1):
            run_id = run.get("id", run.get("run_id"))
            if run_id is None:
                print(f"failed run {index}: missing run ID; details skipped")
                continue
            print(f"failed run {index}: id={run_id}")

            if selected["actions_get"] is not None:
                details_tool = selected["actions_get"]
                details_args = {
                    "method": "get_workflow_run",
                    "owner": owner,
                    "repo": repo,
                    "resource_id": str(run_id),
                }
            else:
                details_tool = selected["legacy_run_get"]
                details_args = {"owner": owner, "repo": repo, "run_id": int(run_id)}
            details_ok, details = await _invoke(
                details_tool, details_args, f"failed run {run_id} details"
            )

            if selected["actions_get"] is not None:
                for job_id in _job_ids(details if details_ok else ""):
                    await _invoke(
                        selected["actions_get"],
                        {
                            "method": "get_workflow_job",
                            "owner": owner,
                            "repo": repo,
                            "resource_id": job_id,
                        },
                        f"job {job_id} details",
                    )

            logs_args = {
                "owner": owner,
                "repo": repo,
                "run_id": int(run_id),
                "failed_only": True,
                "return_content": True,
            }
            await _invoke(selected["job_logs"], logs_args, f"failed run {run_id} logs")

        print("Read-only GitHub Actions verification completed.")
        return 0
    except Exception as exc:
        print(f"GITHUB_MCP_CONNECTION_FAILED: {_safe_category(exc)}")
        return 1
    finally:
        await manager.disconnect()


if __name__ == "__main__":
    sys.exit(asyncio.run(verify()))
