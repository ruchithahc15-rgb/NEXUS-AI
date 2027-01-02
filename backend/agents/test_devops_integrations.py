import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from pydantic import Field, create_model
from langchain_core.messages import AIMessage, HumanMessage
from mcp.types import CallToolResult

from backend.agents.devops_agent import (
    call_llm,
    investigate_github_actions,
    investigate_jira_issues,
    investigate_slack,
    build_devops_graph,
    load_devops_tools,
    resolve_repository,
    run_devops_agent,
    should_continue,
    _select_jira_cloud_id,
    _is_empty_mcp_result,
)
from backend.agents.mcp_tool_adapter import load_agent_tools
from backend.auth.models import AuthenticatedUser


_TEST_ADMIN = AuthenticatedUser(user_id=1, email="admin@example.com", role="ADMIN", customer_id=None)


class FakeSession:
    def __init__(self, tool_name, response_text):
        self.tool_name = tool_name
        self.response_text = response_text
        self.calls = []

    async def list_tools(self):
        return SimpleNamespace(
            tools=[
                SimpleNamespace(
                    name=self.tool_name,
                    description="read-only integration test tool",
                    input_schema={
                        "type": "object",
                        "properties": {
                            "query": {"type": "string"},
                        },
                        "required": ["query"],
                    },
                )
            ]
        )

    async def call_tool(self, tool_name, arguments):
        self.calls.append((tool_name, arguments))
        return SimpleNamespace(
            is_error=False,
            content=[SimpleNamespace(text=self.response_text)],
        )


class StructuredResultSession(FakeSession):
    def __init__(self, result):
        super().__init__("test_tool", "unused")
        self.result = result

    async def call_tool(self, tool_name, arguments):
        return self.result


def _adapter_result(result):
    async def run():
        manager = SimpleNamespace(
            sessions={"github": StructuredResultSession(result)}
        )
        tools = await load_agent_tools(manager, ["github"])
        return await tools[0].ainvoke({"query": "test"})

    return asyncio.run(run())


def test_adapter_preserves_snake_case_structured_content():
    result = CallToolResult(
        content=[], structured_content={"workflows": [{"id": 1}]}
    )

    assert '"workflows"' in _adapter_result(result)


def test_adapter_preserves_camel_case_structured_content():
    result = SimpleNamespace(
        is_error=False,
        isError=False,
        structuredContent={"runs": [{"id": 2}]},
        content=[],
    )

    assert '"runs"' in _adapter_result(result)


def test_adapter_distinguishes_empty_result_from_tool_error():
    empty = SimpleNamespace(is_error=False, content=[])
    assert _adapter_result(empty) == "(empty result)"

    error = SimpleNamespace(
        is_error=True,
        content=[SimpleNamespace(text="permission denied")],
    )
    with pytest.raises(RuntimeError, match="permission denied"):
        _adapter_result(error)


def test_jira_cloud_id_selector_accepts_top_level_id_and_cloud_id_records():
    assert _select_jira_cloud_id(
        '[{"id":"cloud-id","url":"https://acme.atlassian.net"}]'
    ) == "cloud-id"
    assert _select_jira_cloud_id(
        [{"cloudId": "cloud-cloud-id", "url": "https://acme.atlassian.net"}]
    ) == "cloud-cloud-id"


@pytest.mark.parametrize("wrapper", ["result", "data", "resources"])
def test_jira_cloud_id_selector_recurses_through_wrappers(wrapper):
    payload = {
        wrapper: {
            "resources": [
                {"cloudId": "nested-cloud", "url": "https://acme.atlassian.net"}
            ]
        }
    }
    assert _select_jira_cloud_id(payload) == "nested-cloud"


@pytest.mark.parametrize("url_field", ["url", "siteUrl", "resourceUrl"])
def test_jira_cloud_id_selector_accepts_supported_url_fields(url_field):
    assert _select_jira_cloud_id(
        {"id": "cloud-url", url_field: "https://acme.atlassian.net"}
    ) == "cloud-url"


@pytest.mark.parametrize(
    "url",
    [
        "http://acme.atlassian.net",
        "https://acme.example.com",
        "https://evil-atlassian.net",
        "https://[malformed",
        "not-a-url",
    ],
)
def test_jira_cloud_id_selector_rejects_invalid_resource_urls(url):
    assert _select_jira_cloud_id({"id": "not-usable", "url": url}) is None


def test_jira_cloud_id_selector_skips_invalid_records_and_selects_first_valid_record():
    payload = {
        "resources": [
            {"id": "missing-url"},
            {"id": "invalid-host", "url": "https://example.com"},
            {"id": "first-valid", "url": "https://one.atlassian.net"},
            {"cloudId": "second-valid", "siteUrl": "https://two.atlassian.net"},
        ]
    }
    assert _select_jira_cloud_id(payload) == "first-valid"


def test_repository_selection_prefers_explicit_question(monkeypatch):
    monkeypatch.setenv("GITHUB_OWNER", "configured-owner")
    monkeypatch.setenv("GITHUB_REPO", "configured-repo")

    assert resolve_repository("Investigate acme/platform latest failures") == (
        "acme", "platform"
    )
    assert resolve_repository("Investigate the configured repository") == (
        "configured-owner", "configured-repo"
    )


def test_repository_selection_returns_none_without_explicit_or_default(monkeypatch):
    monkeypatch.delenv("GITHUB_OWNER", raising=False)
    monkeypatch.delenv("GITHUB_REPO", raising=False)
    monkeypatch.setattr("backend.agents.devops_agent._read_project_setting", lambda name: None)

    assert resolve_repository("Investigate the latest failed deployment") is None


def test_devops_agent_requests_repository_before_connecting(monkeypatch):
    build = AsyncMock()
    monkeypatch.setattr("backend.agents.devops_agent.build_devops_graph", build)
    monkeypatch.setattr("backend.agents.devops_agent._read_project_setting", lambda name: None)

    result = asyncio.run(run_devops_agent("Investigate the latest deployment", user_context=_TEST_ADMIN))

    assert "owner/repository" in result
    build.assert_not_awaited()


class FakeActionTool:
    def __init__(self, name, fields, responses):
        self.name = name
        self.args_schema = create_model(
            f"{name.replace('-', '_')}Args", **fields
        )
        self.responses = list(responses)
        self.calls = []

    async def ainvoke(self, arguments):
        self.calls.append(arguments)
        return self.responses.pop(0)


def _required(annotation):
    return (annotation, Field(...))


def _optional(annotation):
    return (annotation | None, Field(default=None))


def test_github_actions_investigation_runs_workflow_to_logs_sequence():
    actions_list = FakeActionTool(
        "github__actions_list",
        {
            "method": _required(str),
            "owner": _required(str),
            "repo": _required(str),
            "resource_id": _optional(str),
            "workflow_runs_filter": _optional(dict),
        },
        [
            '{"workflows":[{"id":10,"name":"CI"}]}',
            '{"workflow_runs":[{"id":42,"status":"completed","conclusion":"failure"}]}',
            '{"jobs":[{"id":7,"started_at":"2026-01-01","conclusion":"failure"}]}',
        ],
    )
    actions_get = FakeActionTool(
        "github__actions_get",
        {
            "method": _required(str),
            "owner": _required(str),
            "repo": _required(str),
            "resource_id": _required(str),
        },
        ['{"id":42,"status":"completed","conclusion":"failure"}',
         '{"id":7,"name":"build","conclusion":"failure"}'],
    )
    job_logs = FakeActionTool(
        "github__get_job_logs",
        {
            "owner": _required(str),
            "repo": _required(str),
            "run_id": _optional(int),
            "failed_only": _optional(bool),
            "return_content": _optional(bool),
            "job_id": _optional(int),
        },
        ["build failed at test step"],
    )

    evidence = asyncio.run(
        investigate_github_actions(
            [actions_list, actions_get, job_logs], "acme", "platform"
        )
    )

    assert "Workflow discovery result" in evidence
    assert "Failed run 42 details" in evidence
    assert "Failed job logs for run 42" in evidence
    assert [call["method"] for call in actions_list.calls] == [
        "list_workflows", "list_workflow_runs", "list_workflow_jobs"
    ]
    assert [call["method"] for call in actions_get.calls] == [
        "get_workflow_run", "get_workflow_job"
    ]
    assert job_logs.calls[0]["failed_only"] is True


@pytest.mark.parametrize(
    "empty_payload", [{}, [], {"workflows": []}, {"total_count": 0, "workflows": []}]
)
def test_github_workflow_empty_payloads_are_valid_results(empty_payload):
    actions_list = FakeActionTool(
        "github__actions_list",
        {
            "method": _required(str),
            "owner": _required(str),
            "repo": _required(str),
        },
        [json.dumps(empty_payload)],
    )
    evidence = asyncio.run(
        investigate_github_actions([actions_list], "acme", "platform")
    )
    assert "Workflow discovery returned a valid empty result" in evidence
    assert "failed:" not in evidence.lower()


@pytest.mark.parametrize(
    "empty_payload", [{}, [], {"workflow_runs": []}, {"total_count": 0, "workflow_runs": []}]
)
def test_github_run_empty_payloads_are_valid_results(empty_payload):
    actions_list = FakeActionTool(
        "github__actions_list",
        {
            "method": _required(str),
            "owner": _required(str),
            "repo": _required(str),
            "resource_id": _optional(str),
        },
        ['{"workflows":[{"id":10,"name":"CI"}]}', json.dumps(empty_payload)],
    )
    evidence = asyncio.run(
        investigate_github_actions([actions_list], "acme", "platform")
    )
    assert "Workflow run retrieval returned a valid empty result" in evidence
    assert "failed:" not in evidence.lower()


@pytest.mark.parametrize(
    "payload",
    [
        {"workflows": [], "error": "permission denied"},
        {"workflow_runs": [], "isError": True},
        {"total_count": 0, "errors": ["rate limited"]},
    ],
)
def test_github_error_indicators_are_not_classified_as_empty(payload):
    assert _is_empty_mcp_result(json.dumps(payload)) is False


def test_github_total_count_zero_requires_workflow_structure():
    assert _is_empty_mcp_result('{"total_count": 0}') is False
    assert _is_empty_mcp_result('{"total_count": 0, "workflows": []}') is True


def test_github_malformed_run_id_is_reported_without_aborting():
    actions_list = FakeActionTool(
        "github__actions_list",
        {
            "method": _required(str),
            "owner": _required(str),
            "repo": _required(str),
        },
        [
            '{"workflows":[{"id":10,"name":"CI"}]}',
            '{"workflow_runs":[{"id":"not-a-number","status":"failure"}]}',
        ],
    )
    evidence = asyncio.run(
        investigate_github_actions([actions_list], "acme", "platform")
    )
    assert "malformed_response: invalid run ID" in evidence
    assert "ValueError" not in evidence


def test_github_job_without_timestamps_is_eligible_for_detail_lookup():
    actions_list = FakeActionTool(
        "github__actions_list",
        {
            "method": _required(str),
            "owner": _required(str),
            "repo": _required(str),
            "resource_id": _optional(str),
        },
        [
            '{"workflows":[{"id":10,"name":"CI"}]}',
            '{"workflow_runs":[{"id":42,"status":"failure"}]}',
            '{"jobs":[{"id":7,"name":"build","conclusion":"failure"}]}',
        ],
    )
    actions_get = FakeActionTool(
        "github__actions_get",
        {
            "method": _required(str),
            "owner": _required(str),
            "repo": _required(str),
            "resource_id": _required(str),
        },
        ['{"id":42}', '{"id":7,"name":"build"}'],
    )
    logs = FakeActionTool(
        "github__get_job_logs",
        {"owner": _required(str), "repo": _required(str), "run_id": _optional(int), "failed_only": _optional(bool)},
        ["failure log"],
    )
    asyncio.run(investigate_github_actions(
        [actions_list, actions_get, logs], "acme", "platform"
    ))
    assert actions_get.calls[-1]["method"] == "get_workflow_job"
    assert actions_get.calls[-1]["resource_id"] == "7"


def test_github_actions_investigation_reports_missing_or_incompatible_tools():
    missing = asyncio.run(
        investigate_github_actions([], "acme", "platform")
    )
    assert "unavailable" in missing

    incompatible = FakeActionTool(
        "github__actions_list",
        {"owner": _required(str), "repo": _required(str)},
        [],
    )
    result = asyncio.run(
        investigate_github_actions([incompatible], "acme", "platform")
    )
    assert "incompatible" in result


def test_jira_investigation_builds_bounded_jql_and_extracts_issue_fields():
    resources = FakeActionTool(
        "jira__getAccessibleAtlassianResources",
        {},
        ['[{"id":"cloud-123","url":"https://example.atlassian.net"}]'],
    )
    search = FakeActionTool(
        "jira__searchJiraIssuesUsingJql",
        {
            "cloudId": _required(str),
            "jql": _required(str),
            "maxResults": _required(int),
            "fields": _required(list),
        },
        [
            '{"issues":[{"key":"OPS-42","fields":{"summary":"platform deployment failed","status":{"name":"Open"},"description":{"type":"doc","content":[{"type":"paragraph","content":[{"text":"CI workflow failed"}]}]}}}]}',
        ],
    )

    result = asyncio.run(
        investigate_jira_issues(
            [resources, search],
            ("acme", "platform"),
            "Failed run 42 details: workflow deploy failed",
        )
    )

    assert "OPS-42" in result
    assert "platform deployment failed" in result
    assert "Open" in result
    assert "CI workflow failed" in result
    assert "updated >= -30d" in search.calls[0]["jql"]
    assert "platform" in search.calls[0]["jql"]
    assert "workflow" in search.calls[0]["jql"]
    assert "42" in search.calls[0]["jql"]
    assert "candidates only" in result
    assert search.calls[0]["cloudId"] == "cloud-123"


def test_jira_investigation_handles_missing_search_tool_without_claiming_findings():
    result = asyncio.run(
        investigate_jira_issues(
            [], ("acme", "platform"), "Failed run 42"
        )
    )

    assert "Jira search tool is unavailable" in result
    assert "confirmed" in result


def test_jira_investigation_supports_cloud_id_schema_and_validates_resource():
    resources = FakeActionTool(
        "jira__getAccessibleAtlassianResources",
        {},
        ['[{"id":"not-a-cloud-id","url":"https://example.com"}]'],
    )
    search = FakeActionTool(
        "jira__search_issues",
        {
            "cloud_id": _required(str),
            "jql": _required(str),
        },
        ['{"issues":[]}'],
    )

    result = asyncio.run(
        investigate_jira_issues(
            [resources, search], ("acme", "platform"), "Failed run 42"
        )
    )

    assert "no cloud ID" in result
    assert search.calls == []


def test_jira_empty_response_is_not_reported_as_unparseable():
    resources = FakeActionTool(
        "jira__getAccessibleAtlassianResources",
        {},
        ['[{"id":"cloud-123","url":"https://acme.atlassian.net"}]'],
    )
    search = FakeActionTool(
        "jira__searchJiraIssuesUsingJql",
        {"cloudId": _required(str), "jql": _required(str)},
        ['{"issues":[]}'],
    )

    result = asyncio.run(
        investigate_jira_issues(
            [resources, search], ("acme", "platform"), "Failed run 42"
        )
    )

    assert "valid empty result" in result
    assert "no parseable issue records" not in result


def test_jira_only_emits_candidates_matching_meaningful_github_terms():
    search = FakeActionTool(
        "jira__search_issues",
        {"jql": _required(str)},
        ['{"issues":['
         '{"key":"OPS-1","fields":{"summary":"unrelated cleanup","status":"Open"}},'
         '{"key":"OPS-2","fields":{"summary":"platform workflow failure","status":"Open"}}'
         ']}'],
    )
    result = asyncio.run(
        investigate_jira_issues(
            [search], ("acme", "platform"),
            'Failed workflow "platform-ci" on branch "main"',
        )
    )
    assert "OPS-2" in result
    assert "OPS-1" not in result


def test_jira_supports_valid_cloud_id_schema_variant():
    resources = FakeActionTool(
        "jira__getAccessibleAtlassianResources", {},
        ['[{"id":"cloud-456","url":"https://acme.atlassian.net"}]'],
    )
    search = FakeActionTool(
        "jira__search_issues",
        {"cloud_id": _required(str), "jql": _required(str)},
        ['{"issues":[]}'],
    )
    asyncio.run(investigate_jira_issues(
        [resources, search], ("acme", "platform"), "Failed run 42"
    ))
    assert search.calls[0]["cloud_id"] == "cloud-456"


def test_jira_relevance_matches_description_branch_sha_and_failure_variants():
    search = FakeActionTool(
        "jira__search_issues",
        {"jql": _required(str)},
        ['{"issues":['
         '{"key":"OPS-1","fields":{"summary":"pipeline issue",'
         '"description":"Failure on branch feature/payments"}},'
         '{"key":"OPS-2","fields":{"summary":"release investigation",'
         '"description":"commit abcdef1234567 caused the failure"}},'
         '{"key":"OPS-3","fields":{"summary":"deployment workflow incident",'
         '"description":"generic operational note"}}'
         ']}'],
    )
    result = asyncio.run(investigate_jira_issues(
        [search], ("acme", "platform"),
        'workflow name: deploy-prod; branch: feature/payments; '
        'sha: abcdef1234567; error: failed',
    ))
    assert "OPS-1" in result
    assert "OPS-2" in result
    assert "OPS-3" not in result
    assert "matched_terms=" in result


def test_jira_rejects_non_atlassian_cloud_resource_hostnames():
    resources = FakeActionTool(
        "jira__getAccessibleAtlassianResources", {},
        ['[{"id":"cloud-bad","url":"https://evil-atlassian.net"}]'],
    )
    search = FakeActionTool(
        "jira__search_issues",
        {"cloud_id": _required(str), "jql": _required(str)},
        ['{"issues":[]}'],
    )
    result = asyncio.run(investigate_jira_issues(
        [resources, search], ("acme", "platform"), "Failed run 42"
    ))
    assert "no cloud ID" in result
    assert search.calls == []


def test_slack_investigation_runs_as_final_read_only_context_phase():
    search = FakeActionTool(
        "slack__slack_search_public",
        {
            "keywords": _required(list),
            "natural_language_query": _required(str),
            "limit": _required(int),
        },
        ['{"messages":[{"text":"deployment blocked"}]}'],
    )

    result = asyncio.run(
        investigate_slack(
            [search], ("acme", "platform"), "Failed run 42", "Jira candidate OPS-42"
        )
    )

    assert "Slack search result" in result
    assert "Jira context was completed before Slack search: True" in result
    assert search.calls[0]["limit"] == 10


def test_slack_search_includes_jira_keys_and_matched_terms():
    search = FakeActionTool(
        "slack__slack_search_messages",
        {
            "keywords": _required(list),
            "natural_language_query": _required(str),
            "limit": _required(int),
        },
        ['{"messages":[{"text":"release blocked"}]}'],
    )
    asyncio.run(investigate_slack(
        [search], ("acme", "platform"), "Failed run 42",
        "Jira candidate OPS-42: summary='release blocker'; matched_terms=['platform']",
    ))
    assert "OPS-42" in search.calls[0]["keywords"]
    assert "platform" in search.calls[0]["keywords"]


def test_slack_empty_messages_are_valid_empty_results():
    search = FakeActionTool(
        "slack__slack_search_public",
        {"keywords": _required(list), "natural_language_query": _required(str), "limit": _required(int)},
        ['{"messages":[]}'],
    )
    result = asyncio.run(investigate_slack(
        [search], ("acme", "platform"), "Failed run 42", "No Jira candidates"
    ))
    assert "valid empty result" in result


def test_slack_permission_failure_is_sanitized_and_categorized():
    class FailingTool(FakeActionTool):
        async def ainvoke(self, arguments):
            raise RuntimeError("403 forbidden: token details must not leak")

    search = FailingTool(
        "slack__slack_search_public",
        {"keywords": _required(list), "natural_language_query": _required(str), "limit": _required(int)},
        [],
    )
    result = asyncio.run(investigate_slack(
        [search], ("acme", "platform"), "Failed run 42", "No Jira candidates"
    ))
    assert "permission: tool invocation failed" in result
    assert "token details" not in result


def test_slack_authorized_channel_history_tools_are_used_when_registered():
    search = FakeActionTool(
        "slack__slack_search_public",
        {"keywords": _required(list), "natural_language_query": _required(str), "limit": _required(int)},
        ['{"messages":[{"text":"release blocked"}]}'],
    )
    channels = FakeActionTool(
        "slack__slack_list_user_channels",
        {"types": _optional(str), "limit": _optional(int), "format": _optional(str)},
        ['{"channels":[{"id":"C1","name":"platform-deploy"}]}'],
    )
    history = FakeActionTool(
        "slack__slack_read_channel",
        {"channel_id": _required(str), "limit": _optional(int)},
        ['{"messages":[{"text":"blocked"}]}'],
    )
    result = asyncio.run(investigate_slack(
        [search, channels, history], ("acme", "platform"), "Failed run 42", "No Jira candidates"
    ))
    assert "#platform-deploy history" in result
    assert history.calls[0]["channel_id"] == "C1"


def test_slack_channel_history_runs_after_empty_message_search():
    search = FakeActionTool(
        "slack__slack_search_public",
        {"keywords": _required(list), "natural_language_query": _required(str), "limit": _required(int)},
        ['{"messages":[]}'],
    )
    channels = FakeActionTool(
        "slack__slack_list_user_channels",
        {"types": _optional(str), "limit": _optional(int), "format": _optional(str)},
        ['{"channels":[{"id":"C2","name":"release-ops"}]}'],
    )
    history = FakeActionTool(
        "slack__slack_read_channel",
        {"channel_id": _required(str), "limit": _optional(int)},
        ['{"messages":[{"text":"release blocked"}]}'],
    )
    result = asyncio.run(investigate_slack(
        [search, channels, history], ("acme", "platform"), "Failed run 42", "No Jira candidates"
    ))
    assert "valid empty result" in result
    assert "#release-ops history" in result


def test_slack_channel_history_runs_after_search_failure():
    class FailingSearch(FakeActionTool):
        async def ainvoke(self, arguments):
            raise RuntimeError("429 rate limit")

    search = FailingSearch(
        "slack__slack_search_messages",
        {"keywords": _required(list), "natural_language_query": _required(str), "limit": _required(int)},
        [],
    )
    channels = FakeActionTool(
        "slack__slack_list_user_channels",
        {"types": _optional(str), "limit": _optional(int), "format": _optional(str)},
        ['{"channels":[{"id":"C3","name":"incident-room"}]}'],
    )
    history = FakeActionTool(
        "slack__slack_read_channel",
        {"channel_id": _required(str), "limit": _optional(int)},
        ['{"messages":[]}'],
    )
    result = asyncio.run(investigate_slack(
        [search, channels, history], ("acme", "platform"), "Failed run 42", "No Jira candidates"
    ))
    assert "rate_limit: tool invocation failed" in result
    assert "#incident-room returned a valid empty result" in result


def test_final_synthesis_receives_all_phase_evidence():
    response = SimpleNamespace(content="final report")
    async def run():
        with patch(
            "backend.agents.devops_agent.ainvoke_with_fallback",
            new=AsyncMock(return_value=response),
        ) as invoke:
            await call_llm(
                {"messages": []}, [], ("acme", "platform"),
                "GitHub confirmed\nJira candidate OPS-42\nSlack supporting evidence",
            )
            return invoke
    invoke = asyncio.run(run())
    contents = "\n".join(str(message.content) for message in invoke.await_args.kwargs["messages"])
    assert "GitHub confirmed" in contents
    assert "Jira candidate OPS-42" in contents
    assert "Slack supporting evidence" in contents


def test_build_graph_runs_github_then_jira_then_slack_before_llm_graph():
    order = []

    class FakeGraph:
        def add_node(self, *args):
            pass

        def add_edge(self, *args):
            pass

        def add_conditional_edges(self, *args):
            pass

        def compile(self):
            return self

    async def fake_github(*args):
        order.append("github")
        return "github evidence"

    async def fake_jira(*args):
        order.append("jira")
        return "jira evidence"

    async def fake_slack(*args):
        order.append("slack")
        return "slack evidence"

    async def run():
        with (
            patch(
                "backend.agents.devops_agent.load_devops_tools",
                new=AsyncMock(return_value=(object(), [])),
            ),
            patch("backend.agents.devops_agent.investigate_github_actions", new=fake_github),
            patch("backend.agents.devops_agent.investigate_jira_issues", new=fake_jira),
            patch("backend.agents.devops_agent.investigate_slack", new=fake_slack),
            patch("backend.agents.devops_agent.StateGraph", return_value=FakeGraph()),
            patch("backend.agents.devops_agent.create_tool_node", return_value=object()),
        ):
            await build_devops_graph(("acme", "platform"), user_context=_TEST_ADMIN)

    asyncio.run(run())
    assert order == ["github", "jira", "slack"]


def test_compiled_graph_delivers_all_integration_evidence_to_final_llm():
    response = AIMessage(content="final synthesis")
    manager = SimpleNamespace()

    async def fake_github(*args):
        return "GITHUB EVIDENCE BLOCK"

    async def fake_jira(*args):
        return "JIRA EVIDENCE BLOCK"

    async def fake_slack(*args):
        return "SLACK EVIDENCE BLOCK"

    async def run():
        with (
            patch(
                "backend.agents.devops_agent.load_devops_tools",
                new=AsyncMock(return_value=(manager, [])),
            ),
            patch("backend.agents.devops_agent.investigate_github_actions", new=fake_github),
            patch("backend.agents.devops_agent.investigate_jira_issues", new=fake_jira),
            patch("backend.agents.devops_agent.investigate_slack", new=fake_slack),
            patch(
                "backend.agents.devops_agent.ainvoke_with_fallback",
                new=AsyncMock(return_value=response),
            ) as invoke,
        ):
            graph, _ = await build_devops_graph(("acme", "platform"), user_context=_TEST_ADMIN)
            result = await graph.ainvoke({"messages": [("user", "Investigate failures")]})
            return result, invoke

    result, invoke = asyncio.run(run())
    contents = "\n".join(
        str(message.content)
        for message in invoke.await_args.kwargs["messages"]
    )
    assert "GITHUB EVIDENCE BLOCK" in contents
    assert "JIRA EVIDENCE BLOCK" in contents
    assert "SLACK EVIDENCE BLOCK" in contents
    assert result["messages"][-1].content == "final synthesis"


@pytest.mark.parametrize(
    ("github_text", "jira_text", "slack_text"),
    [
        (
            "Workflow discovery returned a valid empty result.",
            "Jira search returned a valid empty result.",
            "Slack search returned a valid empty result.",
        ),
        (
            "Workflow discovery tool is unavailable.",
            "Jira search tool is unavailable.",
            "Authorized Slack channel-list/history tools are unavailable.",
        ),
        (
            "Repository under investigation: acme/platform",
            "",
            "Slack search failed: timeout: tool invocation failed",
        ),
    ],
)
def test_compiled_graph_delivers_empty_error_and_partial_status_evidence(
    github_text, jira_text, slack_text
):
    response = AIMessage(content="honest synthesis")
    manager = SimpleNamespace()

    async def run():
        with (
            patch(
                "backend.agents.devops_agent.load_devops_tools",
                new=AsyncMock(return_value=(manager, [])),
            ),
            patch(
                "backend.agents.devops_agent.investigate_github_actions",
                new=AsyncMock(return_value=github_text),
            ),
            patch(
                "backend.agents.devops_agent.investigate_jira_issues",
                new=AsyncMock(return_value=jira_text),
            ),
            patch(
                "backend.agents.devops_agent.investigate_slack",
                new=AsyncMock(return_value=slack_text),
            ),
            patch(
                "backend.agents.devops_agent.ainvoke_with_fallback",
                new=AsyncMock(return_value=response),
            ) as invoke,
        ):
            graph, _ = await build_devops_graph(("acme", "platform"), user_context=_TEST_ADMIN)
            await graph.ainvoke({"messages": [("user", "Investigate failures")]})
            return invoke

    invoke = asyncio.run(run())
    contents = "\n".join(
        str(message.content)
        for message in invoke.await_args.kwargs["messages"]
    )
    for evidence in (github_text, jira_text, slack_text):
        if evidence:
            assert evidence in contents


def test_langgraph_continues_when_last_message_has_tool_calls():
    tool_call_message = AIMessage(
        content="",
        tool_calls=[{
            "name": "github__actions_list",
            "args": {},
            "id": "call-1",
        }],
    )
    assert should_continue({"messages": [tool_call_message]}) == "tools"
    assert should_continue({"messages": [HumanMessage(content="done")]}) == "__end__"


@pytest.mark.parametrize(
    ("server_name", "mcp_tool_name", "query", "expected"),
    [
        (
            "github",
            "actions_list",
            "failed workflow runs and job details",
            "github workflow failure evidence",
        ),
        (
            "jira",
            "jira__searchJiraIssuesUsingJql",
            "deployment bugs and release blockers",
            "jira deployment tickets",
        ),
        (
            "slack",
            "slack_search_public",
            "deployment failures CI/CD release blockers",
            "slack incident discussion",
        ),
    ],
)
def test_read_only_server_tool_is_adapted_and_invoked(
    server_name, mcp_tool_name, query, expected
):
    session = FakeSession(mcp_tool_name, expected)
    manager = SimpleNamespace(sessions={server_name: session})

    async def run():
        tools = await load_agent_tools(manager, [server_name])
        assert len(tools) == 1
        return await tools[0].ainvoke({"query": query})

    result = asyncio.run(run())

    assert result == expected
    assert session.calls == [(mcp_tool_name, {"query": query})]


def test_devops_loader_connects_all_servers_and_loads_tools():
    manager = SimpleNamespace(
        connect_github=AsyncMock(),
        connect_jira=AsyncMock(),
        connect_slack=AsyncMock(),
        disconnect=AsyncMock(),
    )
    tools = [
        SimpleNamespace(name="github__actions_list"),
        SimpleNamespace(name="jira__searchJiraIssuesUsingJql"),
        SimpleNamespace(name="slack__slack_search_public"),
    ]

    async def run():
        with (
            patch(
                "backend.agents.devops_agent.MCPClientManager",
                return_value=manager,
            ),
            patch(
                "backend.agents.devops_agent.load_agent_tools",
                new=AsyncMock(return_value=tools),
            ) as load_tools,
        ):
            result_manager, result_tools = await load_devops_tools(_TEST_ADMIN)
        return result_manager, result_tools, load_tools

    result_manager, result_tools, load_tools = asyncio.run(run())

    assert result_manager is manager
    assert result_tools == tools
    manager.connect_github.assert_awaited_once()
    manager.connect_jira.assert_awaited_once()
    manager.connect_slack.assert_awaited_once()
    load_tools.assert_awaited_once_with(
        manager, ["github", "jira", "slack"]
    )


def test_devops_llm_receives_tools_from_all_three_servers():
    tools = ["github-tool", "jira-tool", "slack-tool"]
    state = {"messages": []}
    response = SimpleNamespace(content="correlated deployment evidence")

    async def run():
        with patch(
            "backend.agents.devops_agent.ainvoke_with_fallback",
            new=AsyncMock(return_value=response),
        ) as invoke:
            result = await call_llm(state, tools)
        return result, invoke

    result, invoke = asyncio.run(run())

    assert result == {"messages": [response]}
    assert invoke.await_args.kwargs["tools"] == tools
