
import ast
import json
import os
import re
from pathlib import Path
from typing import Any, TypedDict, Annotated
from urllib.parse import urlparse

from langchain_core.messages import BaseMessage, SystemMessage
from langgraph.graph.message import add_messages
from langgraph.prebuilt import ToolNode
from langgraph.graph import END, StateGraph, START

from backend.llm.llm_fallback import ainvoke_with_fallback
from backend.mcp_servers.client_manager import MCPClientManager
from backend.agents.agent_execution import disconnect_manager_safely, run_agent_graph
from backend.agents.mcp_tool_adapter import filter_read_only_tools, load_agent_tools
from backend.auth.models import AuthenticatedUser


def _require_admin_user_context(user_context: AuthenticatedUser | None) -> AuthenticatedUser:
    if not isinstance(user_context, AuthenticatedUser) or user_context.role != "ADMIN":
        raise PermissionError("Administrator user_context is required for DevOps.")
    return user_context


DEVOPS_READ_ONLY_TOOLS = frozenset({
    "github__actions_list",
    "github__actions_get",
    "github__get_job_logs",
    "github__list_workflows",
    "github__list_workflow_runs",
    "github__get_workflow_run",
    "github__list_workflow_jobs",
    "jira__getAccessibleAtlassianResources",
    "jira__searchJiraIssuesUsingJql",
    "jira__search_issues",
    "jira__searchJiraIssues",
    "jira__search_jira_issues_using_jql",
    "slack__slack_search_public",
    "slack__slack_search_messages",
    "slack__slack_list_user_channels",
    "slack__slack_read_channel",
})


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

Jira search guidelines:
11. Always include a restrictive condition in every Jira JQL search.
12. Never execute an unrestricted JQL query.
13. For recent issues, use a condition such as:
    updated >= -30d ORDER BY updated DESC
14. When searching for deployment-related issues, combine the
    date restriction with relevant keywords where appropriate.
15. If a Jira search fails because of invalid JQL, correct the
    query and retry with a restrictive condition.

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

Final report requirements:
- Separate confirmed findings, candidate Jira issues, supporting Slack evidence,
  supporting evidence, tool errors, and unavailable data.
- Do not present a candidate Jira issue as a confirmed relationship.
- Do not treat an empty result, permission error, API error, or unavailable tool
  as proof that the underlying data does not exist.
"""


class DevOpsState(TypedDict):
    messages: Annotated[list[BaseMessage], add_messages]


_REPOSITORY_PATTERN = re.compile(
    r"(?<![A-Za-z0-9_.-])"
    r"(?:https?://github\.com/)?"
    r"(?P<owner>[A-Za-z0-9][A-Za-z0-9_.-]*)/"
    r"(?P<repo>[A-Za-z0-9][A-Za-z0-9_.-]*)(?:\.git)?"
    r"(?![A-Za-z0-9_.-])"
)
_MAX_FAILED_RUNS_TO_INSPECT = 3
_MAX_JIRA_ISSUES = 10
_MAX_CORRELATION_TERMS = 12


def _read_project_setting(name: str) -> str | None:
    """Read a non-secret setting with process environment precedence."""
    value = os.getenv(name)
    if value and value.strip():
        return value.strip()

    env_file = Path(__file__).resolve().parents[2] / ".env"
    if not env_file.is_file():
        return None

    for line in env_file.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, raw_value = line.split("=", 1)
        if key.strip().upper() == name.upper():
            value = raw_value.strip().strip('"').strip("'")
            return value or None
    return None


def resolve_repository(question: str) -> tuple[str, str] | None:
    """Resolve an explicit owner/repo, then the configured default."""
    match = _REPOSITORY_PATTERN.search(question or "")
    if match:
        return match.group("owner"), match.group("repo")

    owner = _read_project_setting("GITHUB_OWNER")
    repo = _read_project_setting("GITHUB_REPO")
    if owner and repo:
        return owner, repo
    return None


def repository_request_message() -> str:
    return (
        "Please specify the GitHub repository to investigate using the form "
        "owner/repository (for example, acme/platform)."
    )


def _tool_fields(tool: Any) -> set[str]:
    schema = getattr(tool, "args_schema", None)
    fields = getattr(schema, "model_fields", None)
    return set(fields) if fields else set()


def _required_tool_fields(tool: Any) -> set[str]:
    schema = getattr(tool, "args_schema", None)
    fields = getattr(schema, "model_fields", None) or {}
    return {name for name, field in fields.items() if field.is_required()}


def _build_tool_arguments(tool: Any, values: dict[str, Any]) -> dict[str, Any] | None:
    """Validate arguments against the registered MCP-derived schema."""
    fields = _tool_fields(tool)
    if not fields:
        return {} if not values else None
    args = {key: value for key, value in values.items() if key in fields}
    if not _required_tool_fields(tool).issubset(args):
        return None
    try:
        validated = tool.args_schema.model_validate(args)
        return validated.model_dump(exclude_none=True)
    except Exception:
        return None


def _find_tool(tools: list[Any], *names: str) -> Any | None:
    by_name = {getattr(tool, "name", ""): tool for tool in tools}
    for name in names:
        if name in by_name:
            return by_name[name]
    return None


def _compatible_tool(tool: Any | None, fields: set[str]) -> Any | None:
    if tool is not None and fields.issubset(_tool_fields(tool)):
        return tool
    return None


async def _invoke_read_only_tool(
    tool: Any | None,
    values: dict[str, Any],
    required_fields: set[str] | None = None,
) -> tuple[bool, str]:
    if tool is None:
        return False, "tool is not registered"
    if required_fields and not required_fields.issubset(_tool_fields(tool)):
        return False, "registered tool schema is incompatible with required arguments"
    args = _build_tool_arguments(tool, values)
    if args is None:
        return False, "registered tool schema is incompatible with required arguments"
    try:
        result = await tool.ainvoke(args)
        return True, str(result)
    except Exception as exc:
        # Keep provider/MCP diagnostics useful without echoing response bodies
        # or credentials into the agent context.
        return False, f"{_safe_tool_error_category(exc)}: tool invocation failed"


def _safe_tool_error_category(exc: Exception) -> str:
    """Return a stable, credential-safe category for an MCP/tool failure."""
    text = str(exc).lower()
    if any(token in text for token in ("permission", "forbidden", "unauthorized", "401", "403")):
        return "permission"
    if any(token in text for token in ("invalid jql", "invalid query", "malformed query")):
        return "invalid_query"
    if "timeout" in text or "timed out" in text:
        return "timeout"
    if any(token in text for token in ("rate limit", "quota", "429")):
        return "rate_limit"
    if any(token in text for token in ("malformed", "parse", "schema", "validation")):
        return "malformed_response"
    return "api_error"


def _json_value(value: str) -> Any:
    try:
        return json.loads(value)
    except (TypeError, ValueError):
        return value


def _walk_dicts(value: Any):
    value = _json_value(value) if isinstance(value, str) else value
    if isinstance(value, dict):
        yield value
        for child in value.values():
            yield from _walk_dicts(child)
    elif isinstance(value, list):
        for child in value:
            yield from _walk_dicts(child)


def _failed_run_ids(value: Any) -> list[str]:
    found: list[str] = []
    for item in _walk_dicts(value):
        conclusion = str(item.get("conclusion", "")).lower()
        status = str(item.get("status", "")).lower()
        if conclusion != "failure" and status not in {"failure", "failed"}:
            continue
        run_id = item.get("id", item.get("run_id"))
        if run_id is not None and str(run_id) not in found:
            found.append(str(run_id))
    return found


def _job_ids(value: Any) -> list[str]:
    found: list[str] = []
    for item in _walk_dicts(value):
        if not (
            "started_at" in item
            or "completed_at" in item
            or ("id" in item and ("name" in item or "conclusion" in item))
        ):
            continue
        job_id = item.get("id", item.get("job_id"))
        if job_id is not None and str(job_id) not in found:
            found.append(str(job_id))
    return found


def _jira_text(value: Any) -> str:
    """Flatten Jira text/ADF content without inventing missing text."""
    value = _json_value(value) if isinstance(value, str) else value
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        return " ".join(part for part in (_jira_text(item) for item in value) if part)
    if isinstance(value, dict):
        if isinstance(value.get("text"), str):
            return value["text"]
        if "content" in value:
            return _jira_text(value["content"])
        return " ".join(
            part for part in (_jira_text(item) for item in value.values()) if part
        )
    return ""


def _jira_issue_records(
    value: Any, matched_terms: list[str]
) -> list[dict[str, Any]]:
    """Extract common Jira issue fields from structured or JSON text results."""
    value = _json_value(value)
    candidates: list[dict[str, Any]] = []
    for item in _walk_dicts(value):
        key = item.get("key")
        if not isinstance(key, str) or not re.fullmatch(r"[A-Z][A-Z0-9_]*-\d+", key):
            continue
        fields = item.get("fields") if isinstance(item.get("fields"), dict) else item
        status = fields.get("status", "")
        if isinstance(status, dict):
            status = status.get("name", "")
        searchable = _normalize_correlation_text(" ".join(
            _jira_text(fields.get(name, ""))
            for name in ("summary", "description", "status")
        ))
        issue_matches = [term for term in matched_terms if _term_matches(term, searchable)]
        record = {
            "key": key,
            "summary": _jira_text(fields.get("summary", "")),
            "status": _jira_text(status),
            "description": _jira_text(fields.get("description", "")),
            "matched_terms": issue_matches,
            "relationship": "potentially_related",
        }
        if not any(existing["key"] == key for existing in candidates):
            candidates.append(record)
    return candidates


def _normalize_correlation_text(value: str) -> str:
    """Normalize punctuation and common failure inflections conservatively."""
    value = re.sub(r"[^a-zA-Z0-9]+", " ", value).casefold()
    value = re.sub(r"\s+", " ", value).strip()
    replacements = {
        "failed": "fail",
        "failure": "fail",
        "failing": "fail",
        "errors": "error",
    }
    return " ".join(replacements.get(word, word) for word in value.split())


def _term_matches(term: str, normalized_text: str) -> bool:
    normalized_term = _normalize_correlation_text(term)
    if not normalized_term:
        return False
    return (
        normalized_term in normalized_text
        or normalized_term.replace(" ", "") in normalized_text.replace(" ", "")
    )


def _correlation_terms(
    owner: str, repo: str, github_evidence: str
) -> list[str]:
    terms = [owner, repo, "deployment", "workflow", "CI/CD", "incident"]
    patterns = (
        r'"(?:workflow_name|workflow|name)"\s*:\s*"([^"\n]+)"',
        r'(?:workflow(?: name)?|job(?: name)?)\s*[:=]\s*["\']?([^,;\n"\']+)',
        r'"branch"\s*:\s*"([^"\n]+)"',
        r'(?:branch|ref)\s*[:=]\s*["\']?([^,;\n"\']+)',
        r'"(?:sha|commit)"\s*:\s*"([0-9a-fA-F]{7,40})"',
        r'(?:sha|commit)\s*[:=]\s*["\']?([0-9a-fA-F]{7,40})',
        r'"message"\s*:\s*"([^"\n]+)"',
        r'(?:error|failure|failed|logs?)\s*[:=]\s*["\']?([^\n"\']+)',
        r"(?:run|workflow run)\s+(\d+)",
    )
    for pattern in patterns:
        terms.extend(re.findall(pattern, github_evidence, re.I))
    unique_terms: list[str] = []
    for term in terms:
        term = term.strip()
        if (
            term
            and len(term) <= 120
            and term.lower() not in {item.lower() for item in unique_terms}
        ):
            unique_terms.append(term)
        if len(unique_terms) >= _MAX_CORRELATION_TERMS:
            break
    return unique_terms


def _meaningful_correlation_terms(owner: str, repo: str, github_evidence: str) -> list[str]:
    generic = {"deployment", "workflow", "ci/cd", "incident"}
    return [term for term in _correlation_terms(owner, repo, github_evidence)
            if term.lower() not in generic]


def _jira_evidence_terms(jira_evidence: str) -> list[str]:
    """Extract bounded Jira identifiers and terms already emitted as evidence."""
    terms = re.findall(r"\b[A-Z][A-Z0-9_]*-\d+\b", jira_evidence)
    for match in re.findall(r"matched_terms=(\[[^\]]*\])", jira_evidence):
        try:
            values = ast.literal_eval(match)
        except (SyntaxError, ValueError):
            values = []
        if isinstance(values, list):
            terms.extend(str(value) for value in values if isinstance(value, str))
    for summary in re.findall(r"summary='([^']+)'", jira_evidence):
        terms.extend(re.findall(r"[A-Za-z0-9][A-Za-z0-9_-]{2,}", summary))
    unique = []
    for term in terms:
        if term and len(term) <= 120 and term.lower() not in {item.lower() for item in unique}:
            unique.append(term)
        if len(unique) >= 8:
            break
    return unique


def _jira_search_jql(owner: str, repo: str, github_evidence: str) -> str:
    """Build bounded JQL from known repository/failure terms only."""
    terms = _correlation_terms(owner, repo, github_evidence)

    clauses = []
    for term in terms:
        escaped = term.replace("\\", "\\\\").replace('"', '\\"')
        clauses.append(f'text ~ "{escaped}"')
    return "updated >= -30d AND (" + " OR ".join(clauses) + ") ORDER BY updated DESC"


def _select_jira_cloud_id(value: Any) -> str | None:
    """Select the first valid Cloud ID from nested accessible-resource data."""
    payload = _json_value(value)
    for record in _walk_dicts(payload):
        resource_url = (
            record.get("url")
            or record.get("siteUrl")
            or record.get("resourceUrl")
        )
        if not isinstance(resource_url, str) or not resource_url.strip():
            continue
        try:
            parsed_url = urlparse(resource_url.strip())
            hostname = (parsed_url.hostname or "").lower()
            valid_atlassian_url = (
                parsed_url.scheme == "https"
                and (hostname == "atlassian.net" or hostname.endswith(".atlassian.net"))
            )
        except ValueError:
            valid_atlassian_url = False
        if valid_atlassian_url:
            for cloud_id in (record.get("id"), record.get("cloudId")):
                if isinstance(cloud_id, str) and cloud_id.strip():
                    return cloud_id.strip()
    return None


def _is_empty_mcp_result(value: Any) -> bool:
    if value == "(empty result)" or value in ("", "{}", "[]"):
        return True
    parsed = _json_value(value)
    if parsed == {} or parsed == []:
        return True
    if not isinstance(parsed, dict):
        return False
    error_keys = {"error", "errors", "exception", "is_error", "iserror"}
    if any(
        key in error_keys and parsed.get(key) not in (None, False, "", [], {})
        for key in parsed
    ):
        return False
    if parsed in ({"issues": []}, {"messages": []}, {"workflows": []}, {"workflow_runs": []}):
        return True
    return (
        parsed.get("total_count") == 0
        and ("workflows" in parsed or "workflow_runs" in parsed)
    )


def _coerce_run_id(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    try:
        run_id = int(str(value).strip())
    except (TypeError, ValueError):
        return None
    return run_id if run_id > 0 else None


async def investigate_jira_issues(
    tools: list[Any],
    repository: tuple[str, str],
    github_evidence: str,
) -> str:
    """Search Jira read-only for bounded candidates related to GitHub evidence."""
    search_tool = _find_tool(
        tools,
        "jira__searchJiraIssuesUsingJql",
        "jira__search_issues",
        "jira__searchJiraIssues",
        "jira__search_jira_issues_using_jql",
    )
    resources_tool = _find_tool(tools, "jira__getAccessibleAtlassianResources")
    evidence = [
        f"Jira investigation repository: {repository[0]}/{repository[1]}",
        "Jira results are candidates only; no relationship is confirmed by this search.",
    ]
    if search_tool is None:
        return "\n".join(evidence + ["Jira search tool is unavailable."])

    search_fields = _tool_fields(search_tool)
    cloud_id = None
    cloud_field = next(
        (field for field in ("cloudId", "cloud_id") if field in search_fields),
        None,
    )
    if cloud_field:
        if resources_tool is None:
            return "\n".join(evidence + ["Jira cloud resource tool is unavailable."])
        resources_ok, resources = await _invoke_read_only_tool(
            resources_tool, {}
        )
        if not resources_ok:
            return "\n".join(evidence + [f"Jira resource discovery failed: {resources}"])
        cloud_id = _select_jira_cloud_id(resources)
        if cloud_id is None:
            return "\n".join(evidence + ["Jira resource discovery returned no cloud ID."])

    jql = _jira_search_jql(repository[0], repository[1], github_evidence)
    values: dict[str, Any] = {
        **({cloud_field: cloud_id} if cloud_field else {}),
        "jql": jql,
        "maxResults": _MAX_JIRA_ISSUES,
        "fields": ["summary", "status", "description", "issuetype", "priority"],
    }
    ok, result = await _invoke_read_only_tool(search_tool, values)
    if not ok:
        return "\n".join(evidence + [f"Jira search failed: {result}"])
    if _is_empty_mcp_result(result):
        return "\n".join(evidence + ["Jira search returned a valid empty result."])

    correlation_terms = _meaningful_correlation_terms(
        repository[0], repository[1], github_evidence
    )
    issues = _jira_issue_records(result, correlation_terms)
    evidence.append(f"Jira search JQL: {jql}")
    issues = [issue for issue in issues if issue["matched_terms"]]
    evidence.append(f"Jira relevant candidates: {len(issues)}")
    if not issues:
        evidence.append("No Jira issues matched meaningful GitHub investigation evidence.")
        return "\n".join(evidence)
    for issue in issues:
        description = issue["description"][:2000]
        evidence.append(
            "Jira candidate "
            f"{issue['key']}: summary={issue['summary']!r}; "
            f"status={issue['status']!r}; description={description!r}; "
            f"matched_terms={issue['matched_terms']!r}; "
            f"relationship={issue['relationship']}"
        )
    return "\n".join(evidence)


async def investigate_slack(
    tools: list[Any], repository: tuple[str, str], github_evidence: str, jira_evidence: str
) -> str:
    """Run a bounded, read-only Slack search after GitHub and Jira phases."""
    search_tool = _find_tool(
        tools,
        "slack__slack_search_public",
        "slack__slack_search_messages",
    )
    evidence = [
        f"Slack investigation repository: {repository[0]}/{repository[1]}",
        "Slack results are supporting incident context, not proof of causality.",
    ]
    terms = _meaningful_correlation_terms(repository[0], repository[1], github_evidence)
    jira_terms = _jira_evidence_terms(jira_evidence)
    search_terms = list(dict.fromkeys(terms + jira_terms))
    if search_tool is None:
        evidence.append("Slack search tool is unavailable.")
    else:
        values = {
            "keywords": search_terms[:8],
            "natural_language_query": (
                f"Find deployment failures, CI/CD errors and release blockers for "
                f"{repository[0]}/{repository[1]} using GitHub evidence and Jira terms "
                f"{', '.join(jira_terms[:5]) or 'none'}."
            ),
            "limit": 10,
        }
        ok, result = await _invoke_read_only_tool(search_tool, values)
        if not ok:
            evidence.append(f"Slack search failed: {result}")
        elif _is_empty_mcp_result(result):
            evidence.append("Slack search returned a valid empty result.")
        else:
            evidence.append(f"Slack search result: {result}")
        evidence.append(f"Jira context was completed before Slack search: {bool(jira_evidence)}")

    list_tool = _find_tool(tools, "slack__slack_list_user_channels")
    read_tool = _find_tool(tools, "slack__slack_read_channel")
    if list_tool is None or read_tool is None:
        evidence.append("Authorized Slack channel-list/history tools are unavailable.")
        return "\n".join(evidence)

    list_ok, channels = await _invoke_read_only_tool(
        list_tool, {"types": "public_channel,private_channel", "limit": 20, "format": "full"}
    )
    if not list_ok:
        evidence.append(f"Slack channel listing failed: {channels}")
        return "\n".join(evidence)
    channel_terms = [term.lower() for term in search_terms]
    selected = []
    for item in _walk_dicts(channels):
        channel_id = item.get("id", item.get("channel_id"))
        name = item.get("name") or item.get("channel_name")
        if isinstance(channel_id, str) and isinstance(name, str):
            haystack = name.lower()
            if any(term in haystack for term in channel_terms) or any(
                marker in haystack for marker in ("deploy", "ci", "release", "incident")
            ):
                selected.append((channel_id, name))
    for channel_id, name in selected[:3]:
        read_ok, messages = await _invoke_read_only_tool(
            read_tool, {"channel_id": channel_id, "limit": 20}
        )
        if read_ok:
            if _is_empty_mcp_result(messages):
                evidence.append(f"Slack channel #{name} returned a valid empty result.")
            else:
                evidence.append(f"Slack channel #{name} history: {messages}")
        else:
            evidence.append(f"Slack channel #{name} history failed: {messages}")
    return "\n".join(evidence)


async def investigate_github_actions(
    tools: list[Any], owner: str, repo: str
) -> str:
    """Run a bounded, read-only Actions discovery and failure investigation."""
    raw_actions_list = _find_tool(tools, "github__actions_list")
    actions_list = _compatible_tool(
        raw_actions_list,
        {"method", "owner", "repo"},
    )
    legacy_workflows = _find_tool(tools, "github__list_workflows")
    legacy_runs = _find_tool(tools, "github__list_workflow_runs")
    actions_get = _compatible_tool(
        _find_tool(tools, "github__actions_get"),
        {"method", "owner", "repo", "resource_id"},
    )
    legacy_run_get = _find_tool(tools, "github__get_workflow_run")
    legacy_job_list = _find_tool(tools, "github__list_workflow_jobs")
    job_logs = _find_tool(tools, "github__get_job_logs")

    evidence: list[str] = [f"Repository under investigation: {owner}/{repo}"]

    workflow_tool = actions_list or legacy_workflows
    if workflow_tool is None:
        message = (
            "Workflow discovery tool schema is incompatible."
            if raw_actions_list is not None
            else "Workflow discovery tool is unavailable."
        )
        return "\n".join(evidence + [message])

    if workflow_tool is actions_list:
        workflow_args = {
            "method": "list_workflows", "owner": owner, "repo": repo
        }
    else:
        workflow_args = {"owner": owner, "repo": repo}
    workflow_required = {"owner", "repo"}
    if workflow_tool is actions_list:
        workflow_required.add("method")
    ok, workflows = await _invoke_read_only_tool(
        workflow_tool, workflow_args, workflow_required
    )
    if not ok:
        return "\n".join(evidence + [f"Workflow discovery failed: {workflows}"])
    if _is_empty_mcp_result(workflows):
        return "\n".join(evidence + ["Workflow discovery returned a valid empty result."])
    evidence.append(f"Workflow discovery result: {workflows}")

    if actions_list is not None:
        runs_args = {
            "method": "list_workflow_runs",
            "owner": owner,
            "repo": repo,
            "workflow_runs_filter": {"status": "failure"},
        }
        runs_tool = actions_list
    else:
        runs_args = {"owner": owner, "repo": repo}
        runs_tool = legacy_runs
    run_required = {"owner", "repo"}
    if runs_tool is actions_list:
        run_required.add("method")
    ok, runs = await _invoke_read_only_tool(runs_tool, runs_args, run_required)
    if not ok:
        return "\n".join(evidence + [f"Workflow run retrieval failed: {runs}"])
    if _is_empty_mcp_result(runs):
        evidence.append("Workflow run retrieval returned a valid empty result.")
        return "\n".join(evidence)
    evidence.append(f"Workflow run result: {runs}")
    failed_runs = _failed_run_ids(runs)[:_MAX_FAILED_RUNS_TO_INSPECT]
    if not failed_runs:
        evidence.append("No failed runs were present in the returned run data.")
        return "\n".join(evidence)

    for run_id in failed_runs:
        numeric_run_id = _coerce_run_id(run_id)
        if numeric_run_id is None:
            evidence.append(
                f"Failed run {run_id} unavailable: malformed_response: invalid run ID"
            )
            continue
        if actions_get is not None:
            run_args = {
                "method": "get_workflow_run",
                "owner": owner,
                "repo": repo,
                "resource_id": run_id,
            }
            run_tool = actions_get
        else:
            run_args = {"owner": owner, "repo": repo, "run_id": run_id}
            run_tool = legacy_run_get
        run_required = {"owner", "repo"}
        if run_tool is actions_get:
            run_required.update({"method", "resource_id"})
        else:
            run_required.add("run_id")
        ok, run_details = await _invoke_read_only_tool(
            run_tool, run_args, run_required
        )
        if ok:
            evidence.append(f"Failed run {run_id} details: {run_details}")
        else:
            evidence.append(f"Failed run {run_id} details unavailable: {run_details}")

        job_details = run_details if ok else ""
        if actions_list is not None:
            jobs_args = {
                "method": "list_workflow_jobs",
                "owner": owner,
                "repo": repo,
                "resource_id": run_id,
            }
            jobs_tool = actions_list
        else:
            jobs_args = {"owner": owner, "repo": repo, "run_id": run_id}
            jobs_tool = legacy_job_list
        jobs_required = {"owner", "repo"}
        if jobs_tool is actions_list:
            jobs_required.update({"method", "resource_id"})
        else:
            jobs_required.add("run_id")
        jobs_ok, jobs = await _invoke_read_only_tool(
            jobs_tool, jobs_args, jobs_required
        )
        if jobs_ok:
            job_details = jobs
            evidence.append(f"Failed run {run_id} jobs: {jobs}")

        for job_id in _job_ids(job_details):
            if actions_get is None:
                break
            ok, details = await _invoke_read_only_tool(
                actions_get,
                {
                    "method": "get_workflow_job",
                    "owner": owner,
                    "repo": repo,
                    "resource_id": job_id,
                },
                {"method", "owner", "repo", "resource_id"},
            )
            if ok:
                evidence.append(f"Job {job_id} details: {details}")

        logs_args = {
            "owner": owner,
            "repo": repo,
            "run_id": numeric_run_id,
            "failed_only": True,
            "return_content": True,
        }
        ok, logs = await _invoke_read_only_tool(
            job_logs,
            logs_args,
            {"owner", "repo", "run_id", "failed_only"},
        )
        if ok:
            evidence.append(f"Failed job logs for run {run_id}: {logs}")
        else:
            evidence.append(f"Failed job logs for run {run_id} unavailable: {logs}")

    return "\n".join(evidence)


async def load_devops_tools(user_context: AuthenticatedUser | None = None):
    _require_admin_user_context(user_context)
    manager = MCPClientManager()

    try:
        await manager.connect_github()
        await manager.connect_jira()
        await manager.connect_slack()

        tools = await load_agent_tools(
            manager,
            ["github", "jira", "slack"]
        )

        return manager, filter_read_only_tools(tools, DEVOPS_READ_ONLY_TOOLS)


    except BaseException:
        await disconnect_manager_safely(manager)
        raise


async def call_llm(
    state: DevOpsState,
    tools,
    repository: tuple[str, str] | None = None,
    investigation_evidence: str | None = None,
):
    messages = [
        SystemMessage(content=DEVOPS_SYSTEM_PROMPT),
    ]
    if repository:
        messages.append(
            SystemMessage(
                content=(
                    f"Authoritative GitHub repository: {repository[0]}/{repository[1]}. "
                    "Do not investigate another repository."
                )
            )
        )
    if investigation_evidence:
        messages.append(SystemMessage(content=investigation_evidence))
    messages.extend(state["messages"])

    response = await ainvoke_with_fallback(
        messages=messages,
        tools=tools
    )

    return {"messages": [response]}


def create_tool_node(tools):
    return ToolNode(tools)


def should_continue(state: DevOpsState):
    last_message = state["messages"][-1]

    if getattr(last_message, "tool_calls", None):
        return "tools"

    return END


async def build_devops_graph(
    repository: tuple[str, str] | None = None,
    *,
    user_context: AuthenticatedUser | None = None,
):
    user = _require_admin_user_context(user_context)
    manager, tools = await load_devops_tools(user)
    try:
        github_evidence = None
        jira_evidence = None
        slack_evidence = None
        if repository:
            github_evidence = await investigate_github_actions(
                tools, repository[0], repository[1]
            )
            jira_evidence = await investigate_jira_issues(
                tools, repository, github_evidence
            )
            slack_evidence = await investigate_slack(
                tools, repository, github_evidence, jira_evidence
            )

        graph = StateGraph(DevOpsState)

        async def agent_node(state):
            investigation_evidence = "\n".join(
                part
                for part in (github_evidence, jira_evidence, slack_evidence)
                if part
            )
            return await call_llm(state, tools, repository, investigation_evidence)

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
    except BaseException:
        await disconnect_manager_safely(manager)
        raise


async def run_devops_agent(
    question: str,
    *,
    user_context: AuthenticatedUser | None = None,
):
    user = _require_admin_user_context(user_context)
    repository = resolve_repository(question)
    if repository is None:
        return repository_request_message()

    result = await run_agent_graph(
        build_devops_graph(repository, user_context=user),
        {
            "messages": [
                ("user", question)
            ]
        },
        "DevOps",
    )
    return result["messages"][-1].content
