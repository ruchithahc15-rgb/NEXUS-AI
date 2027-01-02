import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langchain_core.tools import StructuredTool
from pydantic import Field, create_model

from backend.agents.customer_operations_agent import (
    CUSTOMER_OPERATIONS_SYSTEM_PROMPT,
    build_customer_operations_graph,
    call_llm,
    investigate_payment_complaints,
    load_customer_operations_tools,
    run_customer_operations_agent,
    should_continue,
)
from backend.auth.models import AuthenticatedUser


_TEST_ADMIN = AuthenticatedUser(user_id=1, email="admin@example.com", role="ADMIN", customer_id=None)


class FakeTool:
    def __init__(self, name, response="[]", error=None):
        self.name = name
        self.response = response
        self.error = error
        self.calls = []

    async def ainvoke(self, arguments):
        self.calls.append(arguments)
        if self.error:
            raise self.error
        result = self.response(arguments) if callable(self.response) else self.response
        if isinstance(result, Exception):
            raise result
        return result


class SchemaFakeTool(FakeTool):
    def __init__(self, name, fields, response="[]", error=None):
        super().__init__(name, response, error)
        self.args_schema = create_model(
            f"{name.replace('-', '_')}Args",
            **{field: (annotation, Field(default=None)) for field, annotation in fields.items()},
        )


def make_langchain_tool(name, response="(empty result)", error=None, fields=None):
    calls = []

    async def invoke(**arguments):
        calls.append(arguments)
        if error:
            raise error
        return response

    tool = StructuredTool.from_function(
        coroutine=invoke,
        name=name,
        description="read-only customer operations test tool",
        args_schema=(
            create_model(
                f"{name.replace('-', '_')}Args",
                **{field: (annotation, Field(default=None)) for field, annotation in fields.items()},
            )
            if fields
            else None
        ),
        infer_schema=bool(fields),
    )
    return tool, calls


def extract_aggregates(evidence):
    line = next(
        line for line in evidence.splitlines()
        if line.startswith("FINAL AUTHORITATIVE AGGREGATES")
    )
    return json.loads(line.split(": ", 1)[1])


def test_loader_connects_both_servers_discovers_tools_and_filters_write_tools():
    manager = SimpleNamespace(
        connect_postgres=AsyncMock(),
        connect_stripe_mock=AsyncMock(),
        disconnect=AsyncMock(),
        sessions={"postgres": object(), "stripe_mock": object()},
    )
    discovered = [
        FakeTool("postgres__get_unresolved_payment_complaints"),
        FakeTool("stripe_mock__get_payment_details"),
        FakeTool("stripe_mock__refund_payment"),
    ]

    async def run():
        with (
            patch(
                "backend.agents.customer_operations_agent.MCPClientManager",
                return_value=manager,
            ),
            patch(
                "backend.agents.customer_operations_agent.load_agent_tools",
                new=AsyncMock(return_value=discovered),
            ) as load_tools,
        ):
            result_manager, tools = await load_customer_operations_tools(_TEST_ADMIN)
        return result_manager, tools, load_tools

    result_manager, tools, load_tools = asyncio.run(run())
    assert result_manager is manager
    assert [tool.name for tool in tools] == [
        "postgres__get_unresolved_payment_complaints",
        "stripe_mock__get_payment_details",
    ]
    manager.connect_postgres.assert_awaited_once()
    manager.connect_stripe_mock.assert_awaited_once()
    load_tools.assert_awaited_once_with(manager, ["postgres", "stripe_mock"])


def test_loader_disconnects_after_partial_connection_failure():
    manager = SimpleNamespace(
        connect_postgres=AsyncMock(),
        connect_stripe_mock=AsyncMock(side_effect=RuntimeError("stripe unavailable")),
        disconnect=AsyncMock(),
    )

    async def run():
        with patch(
            "backend.agents.customer_operations_agent.MCPClientManager",
            return_value=manager,
        ):
            try:
                await load_customer_operations_tools(_TEST_ADMIN)
            except RuntimeError as error:
                return error
        raise AssertionError("expected connection failure")

    error = asyncio.run(run())
    assert "stripe unavailable" in str(error)
    manager.disconnect.assert_awaited_once()


def test_payment_complaint_investigation_guarantees_postgres_and_stripe_mapping():
    postgres = FakeTool(
        "postgres__get_unresolved_payment_complaints",
        '[{"ticket_id":1,"order_id":101,"payment_status":"failed","priority":"High","status":"open"}]',
    )
    stripe = SchemaFakeTool(
        "stripe_mock__get_payment_details",
        {"payment_id": int, "order_id": int},
        lambda arguments: '[{"payment_id":7,"order_id":101,"payment_status":"failed"}]',
    )

    evidence = asyncio.run(investigate_payment_complaints([postgres, stripe]))

    assert postgres.calls == [{}]
    assert stripe.calls == [{"order_id": 101}]
    assert "matching records" in evidence
    assert "PostgreSQL source" in evidence
    assert "Stripe source" in evidence


def test_payment_identifier_is_used_when_available_and_supported():
    postgres = FakeTool(
        "postgres__get_unresolved_payment_complaints",
        '[{"ticket_id":2,"order_id":102,"payment_id":8,"payment_status":"failed"}]',
    )
    stripe = SchemaFakeTool(
        "stripe_mock__get_payment_details",
        {"payment_id": int, "order_id": int},
        '[{"payment_id":8,"order_id":102,"payment_status":"failed"}]',
    )
    asyncio.run(investigate_payment_complaints([postgres, stripe]))
    assert stripe.calls == [{"payment_id": 8}]


def test_payment_complaint_investigation_reports_missing_stripe_record():
    postgres = FakeTool(
        "postgres__get_unresolved_payment_complaints",
        '[{"ticket_id":1,"order_id":202,"payment_status":"failed"}]',
    )
    stripe = SchemaFakeTool(
        "stripe_mock__get_payment_details",
        {"payment_id": int, "order_id": int},
        "[]",
    )

    evidence = asyncio.run(investigate_payment_complaints([postgres, stripe]))

    assert stripe.calls == [{"order_id": 202}]
    assert "Stripe record missing" in evidence
    assert "valid empty result" in evidence


def test_payment_complaint_investigation_reports_conflicting_statuses():
    postgres = FakeTool(
        "postgres__get_unresolved_payment_complaints",
        '[{"ticket_id":1,"order_id":303,"payment_status":"failed"}]',
    )
    stripe = SchemaFakeTool(
        "stripe_mock__get_payment_details",
        {"payment_id": int, "order_id": int},
        '[{"order_id":303,"payment_status":"success"}]',
    )

    evidence = asyncio.run(investigate_payment_complaints([postgres, stripe]))

    assert "conflicting payment statuses" in evidence


def test_payment_complaint_aggregates_multiple_payments_and_conflicting_statuses():
    postgres = FakeTool(
        "postgres__get_unresolved_payment_complaints",
        '[{"ticket_id":1,"order_id":303,"payment_status":"failed"}]',
    )
    stripe = SchemaFakeTool(
        "stripe_mock__get_payment_details",
        {"payment_id": int, "order_id": int},
        '[{"payment_id":1,"order_id":303,"payment_status":"failed"},'
        '{"payment_id":2,"order_id":303,"payment_status":"success"}]',
    )
    evidence = asyncio.run(investigate_payment_complaints([postgres, stripe]))
    counts = extract_aggregates(evidence)
    assert counts["matching_stripe_payments"] == 2
    assert counts["conflicting_payment_statuses"] == 1
    assert counts["ambiguous_payment_relationships"] == 1
    assert "matching_payment_count=2" in evidence


def test_duplicate_complaints_are_counted_but_not_silently_requeried():
    postgres = FakeTool(
        "postgres__get_unresolved_payment_complaints",
        '[{"ticket_id":1,"order_id":404,"payment_status":"failed"},'
        '{"ticket_id":1,"order_id":404,"payment_status":"failed"}]',
    )
    stripe = SchemaFakeTool(
        "stripe_mock__get_payment_details",
        {"payment_id": int, "order_id": int},
        '[{"order_id":404,"payment_status":"failed"}]',
    )
    evidence = asyncio.run(investigate_payment_complaints([postgres, stripe]))
    counts = extract_aggregates(evidence)
    assert counts["postgres_complaint_records"] == 2
    assert counts["unique_complaint_records"] == 1
    assert counts["duplicate_complaint_records"] == 1
    assert len(stripe.calls) == 1
    assert "Duplicate PostgreSQL complaint keys preserved" in evidence


def test_priority_counts_include_critical_high_and_unknown_after_deduplication():
    postgres = FakeTool(
        "postgres__get_unresolved_payment_complaints",
        '[{"ticket_id":1,"order_id":401,"priority":" Critical "},'
        '{"ticket_id":2,"order_id":402,"priority":"High"},'
        '{"ticket_id":3,"order_id":403,"priority":""},'
        '{"ticket_id":4,"order_id":404}]',
    )
    stripe = SchemaFakeTool(
        "stripe_mock__get_payment_details",
        {"payment_id": int, "order_id": int},
        "[]",
    )
    evidence = asyncio.run(investigate_payment_complaints([postgres, stripe]))
    counts = extract_aggregates(evidence)
    assert counts["priority_counts"] == {"Critical": 1, "High": 1, "Unknown": 2}


def test_duplicate_rows_do_not_inflate_priority_counts():
    postgres = FakeTool(
        "postgres__get_unresolved_payment_complaints",
        '[{"ticket_id":1,"order_id":405,"priority":"Critical"},'
        '{"ticket_id":1,"order_id":405,"priority":"Critical"},'
        '{"ticket_id":2,"order_id":406,"priority":"High"}]',
    )
    stripe = SchemaFakeTool(
        "stripe_mock__get_payment_details",
        {"payment_id": int, "order_id": int},
        "[]",
    )
    evidence = asyncio.run(investigate_payment_complaints([postgres, stripe]))
    counts = extract_aggregates(evidence)
    assert counts["priority_counts"] == {"Critical": 1, "High": 1}


def test_identical_inputs_produce_identical_priority_counts():
    payload = '[{"ticket_id":1,"order_id":407,"priority":"High"},{"ticket_id":2,"order_id":408}]'

    def run_once():
        postgres = FakeTool("postgres__get_unresolved_payment_complaints", payload)
        stripe = SchemaFakeTool(
            "stripe_mock__get_payment_details",
            {"payment_id": int, "order_id": int},
            "[]",
        )
        return extract_aggregates(
            asyncio.run(investigate_payment_complaints([postgres, stripe]))
        )["priority_counts"]

    assert run_once() == run_once() == {"High": 1, "Unknown": 1}


def test_identifier_matching_requires_both_identifiers_when_both_exist():
    postgres = FakeTool(
        "postgres__get_unresolved_payment_complaints",
        '[{"ticket_id":1,"order_id":505,"payment_id":9,"payment_status":"failed"}]',
    )
    stripe = SchemaFakeTool(
        "stripe_mock__get_payment_details",
        {"payment_id": int, "order_id": int},
        '[{"payment_id":9,"order_id":999,"payment_status":"failed"}]',
    )
    evidence = asyncio.run(investigate_payment_complaints([postgres, stripe]))
    counts = extract_aggregates(evidence)
    assert counts["identifier_conflicts"] == 1
    assert counts["matching_stripe_payments"] == 0


def test_identifier_matching_supports_one_identifier_and_missing_identifiers():
    postgres = FakeTool(
        "postgres__get_unresolved_payment_complaints",
        '[{"ticket_id":1,"order_id":606,"payment_status":"failed"},'
        '{"ticket_id":2,"payment_id":10,"payment_status":"failed"},'
        '{"ticket_id":3,"payment_status":"failed"}]',
    )
    stripe = SchemaFakeTool(
        "stripe_mock__get_payment_details",
        {"payment_id": int, "order_id": int},
        lambda arguments: (
            '[{"order_id":606,"payment_status":"failed"}]'
            if "order_id" in arguments
            else '[{"payment_id":10,"payment_status":"failed"}]'
        ),
    )
    evidence = asyncio.run(investigate_payment_complaints([postgres, stripe]))
    counts = extract_aggregates(evidence)
    assert counts["matching_stripe_payments"] == 2
    assert counts["ambiguous_payment_relationships"] == 1
    assert len(stripe.calls) == 2
    assert "no compatible payment identifier schema" in evidence


def test_partial_stripe_lookup_failures_are_counted_and_processing_continues():
    postgres = FakeTool(
        "postgres__get_unresolved_payment_complaints",
        '[{"ticket_id":1,"order_id":707,"payment_status":"failed"},'
        '{"ticket_id":2,"order_id":708,"payment_status":"failed"}]',
    )
    stripe = SchemaFakeTool(
        "stripe_mock__get_payment_details",
        {"payment_id": int, "order_id": int},
        lambda arguments: (
            RuntimeError("temporary Stripe failure")
            if arguments["order_id"] == 707
            else '[{"order_id":708,"payment_status":"failed"}]'
        ),
    )
    evidence = asyncio.run(investigate_payment_complaints([postgres, stripe]))
    counts = extract_aggregates(evidence)
    assert counts["stripe_lookup_errors"] == 1
    assert counts["matching_stripe_payments"] == 1
    assert "temporary Stripe failure" not in evidence


def test_payment_complaint_investigation_distinguishes_postgres_empty_and_error():
    empty = FakeTool("postgres__get_unresolved_payment_complaints", "(empty result)")
    stripe = SchemaFakeTool("stripe_mock__get_payment_details", {"order_id": int})
    empty_evidence = asyncio.run(investigate_payment_complaints([empty, stripe]))
    assert "valid empty result" in empty_evidence
    assert stripe.calls == []

    failing = FakeTool(
        "postgres__get_unresolved_payment_complaints",
        error=RuntimeError("database unavailable"),
    )
    error_evidence = asyncio.run(investigate_payment_complaints([failing, stripe]))
    assert "lookup failed" in error_evidence
    assert "valid empty result" not in error_evidence


def test_payment_complaint_investigation_reports_stripe_lookup_error():
    postgres = FakeTool(
        "postgres__get_unresolved_payment_complaints",
        '[{"ticket_id":1,"order_id":404,"payment_status":"failed"}]',
    )
    stripe = SchemaFakeTool(
        "stripe_mock__get_payment_details",
        {"payment_id": int, "order_id": int},
        error=RuntimeError("Stripe service unavailable"),
    )
    evidence = asyncio.run(investigate_payment_complaints([postgres, stripe]))
    assert "Stripe lookup error" in evidence
    assert "Stripe service unavailable" not in evidence


def test_tool_call_continuation_and_final_response():
    tool_call = AIMessage(
        content="",
        tool_calls=[{"name": "stripe_mock__get_payment_details", "args": {}, "id": "1"}],
    )
    assert should_continue({"messages": [tool_call]}) == "tools"
    assert should_continue({"messages": [HumanMessage(content="done")]}) == "__end__"


def test_call_llm_returns_final_response_with_read_only_tools():
    response = AIMessage(content="Payment details retrieved.")
    tools = [FakeTool("stripe_mock__get_payment_details")]

    async def run():
        with patch(
            "backend.agents.customer_operations_agent.ainvoke_with_fallback",
            new=AsyncMock(return_value=response),
        ) as invoke:
            result = await call_llm(
                {"messages": [HumanMessage(content="Find payment 42")]}, tools
            )
            return result, invoke

    result, invoke = asyncio.run(run())
    assert result == {"messages": [response]}
    assert invoke.await_args.kwargs["tools"] == tools
    assert "read-only" in invoke.await_args.kwargs["messages"][0].content


def test_prompt_rejects_unsupported_payment_and_causal_claims():
    assert "funds were captured or not captured" in CUSTOMER_OPERATIONS_SYSTEM_PROMPT
    assert "orders were fulfilled" in CUSTOMER_OPERATIONS_SYSTEM_PROMPT
    assert "gateway/fraud/risk causes" in CUSTOMER_OPERATIONS_SYSTEM_PROMPT


def test_compiled_graph_executes_tool_then_returns_final_llm_response():
    tool_call = AIMessage(
        content="",
        tool_calls=[{"name": "fake_tool", "args": {}, "id": "call-1"}],
    )
    final = AIMessage(content="There are no unresolved complaints.")
    fake_tool, tool_calls = make_langchain_tool("fake_tool")
    manager = SimpleNamespace(disconnect=AsyncMock())

    async def run():
        with (
            patch(
                "backend.agents.customer_operations_agent.load_customer_operations_tools",
                new=AsyncMock(return_value=(manager, [fake_tool])),
            ),
            patch(
                "backend.agents.customer_operations_agent.ainvoke_with_fallback",
                new=AsyncMock(side_effect=[tool_call, final]),
            ) as invoke,
        ):
            graph, _ = await build_customer_operations_graph(user_context=_TEST_ADMIN)
            result = await graph.ainvoke({"messages": [("user", "Check complaints")]})
            return result, invoke

    result, invoke = asyncio.run(run())
    assert result["messages"][-1].content == final.content
    assert invoke.await_count == 2
    assert tool_calls == [{}]


def test_payment_complaint_evidence_is_passed_to_final_llm_synthesis():
    postgres, _ = make_langchain_tool(
        "postgres__get_unresolved_payment_complaints",
        response='[{"ticket_id":1,"order_id":505,"payment_status":"failed","priority":"High"}]',
    )
    stripe, _ = make_langchain_tool(
        "stripe_mock__get_payment_details",
        response='[{"order_id":505,"payment_status":"failed"}]',
        fields={"payment_id": int, "order_id": int},
    )
    manager = SimpleNamespace(disconnect=AsyncMock())
    final = AIMessage(content="Grounded complaint summary")

    async def run():
        with (
            patch(
                "backend.agents.customer_operations_agent.load_customer_operations_tools",
                new=AsyncMock(return_value=(manager, [postgres, stripe])),
            ),
            patch(
                "backend.agents.customer_operations_agent.ainvoke_with_fallback",
                new=AsyncMock(return_value=final),
            ) as invoke,
        ):
            graph, _ = await build_customer_operations_graph(
                "Find unresolved payment complaints",
                user_context=_TEST_ADMIN,
            )
            await graph.ainvoke({"messages": [("user", "Find complaints")]})
            return invoke

    invoke = asyncio.run(run())
    evidence = "\n".join(
        str(message.content) for message in invoke.await_args.kwargs["messages"]
    )
    assert '"postgres_complaint_records": 1' in evidence
    assert '"priority_counts": {"High": 1}' in evidence
    assert "order_id=505" in evidence
    assert "matching records" in evidence


def test_tool_errors_are_returned_to_the_graph_as_tool_messages():
    failing_tool, _ = make_langchain_tool(
        "fake_tool", error=RuntimeError("database unavailable")
    )
    manager = SimpleNamespace(disconnect=AsyncMock())
    tool_call = AIMessage(
        content="",
        tool_calls=[{"name": "fake_tool", "args": {}, "id": "call-1"}],
    )
    final = AIMessage(content="The payment data is unavailable.")

    async def run():
        with (
            patch(
                "backend.agents.customer_operations_agent.load_customer_operations_tools",
                new=AsyncMock(return_value=(manager, [failing_tool])),
            ),
            patch(
                "backend.agents.customer_operations_agent.ainvoke_with_fallback",
                new=AsyncMock(side_effect=[tool_call, final]),
            ),
        ):
            graph, _ = await build_customer_operations_graph(user_context=_TEST_ADMIN)
            return await graph.ainvoke({"messages": [("user", "Check payment data")]})

    result = asyncio.run(run())
    assert result["messages"][-1].content == final.content
    tool_messages = [message for message in result["messages"] if isinstance(message, ToolMessage)]
    assert tool_messages
    assert "database unavailable" in tool_messages[0].content


def test_run_agent_disconnects_after_success():
    manager = SimpleNamespace(disconnect=AsyncMock())
    graph = SimpleNamespace(
        ainvoke=AsyncMock(return_value={"messages": [AIMessage(content="done")]})
    )

    async def run():
        with patch(
            "backend.agents.customer_operations_agent.build_customer_operations_graph",
            new=AsyncMock(return_value=(graph, manager)),
        ):
            result = await run_customer_operations_agent("Find complaints", user_context=_TEST_ADMIN)
        return result

    assert asyncio.run(run()) == "done"
    manager.disconnect.assert_awaited_once()


def test_run_agent_disconnects_after_graph_failure():
    manager = SimpleNamespace(disconnect=AsyncMock())
    graph = SimpleNamespace(ainvoke=AsyncMock(side_effect=RuntimeError("graph failed")))

    async def run():
        with patch(
            "backend.agents.customer_operations_agent.build_customer_operations_graph",
            new=AsyncMock(return_value=(graph, manager)),
        ):
            try:
                await run_customer_operations_agent("Find complaints", user_context=_TEST_ADMIN)
            except RuntimeError as error:
                return error
        raise AssertionError("expected graph failure")

    error = asyncio.run(run())
    assert "graph failed" in str(error)
    manager.disconnect.assert_awaited_once()
