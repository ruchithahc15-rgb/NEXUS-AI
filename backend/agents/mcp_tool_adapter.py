import asyncio
from ast import arguments
import json
import re
import time
from typing import Any, Optional

from pydantic import Field, create_model
from langchain_core.tools import StructuredTool

from backend.agents.agent_execution import get_mcp_tool_timeout_seconds
from backend.observability import emit, metrics, new_trace_id


FORBIDDEN_LLM_IDENTITY_ARGS: frozenset[str] = frozenset({
    "customer_id",
    "user_id",
    "email",
    "customer_email",
    "account_id",
    "role",
    "scope_token",
    "app_current_customer_id",
})


def filter_read_only_tools(tools: list[Any], approved_names: set[str] | frozenset[str]) -> list[Any]:
    """Return only tools explicitly approved by the requesting agent.

    Tool names not present in the allowlist are excluded, including unknown and
    newly added server tools. This is an enforcement boundary, not a prompt
    convention.
    """
    approved = frozenset(approved_names)
    return [
        tool for tool in tools
        if getattr(tool, "name", None) in approved
    ]


def _python_type(schema: dict):
    schema_type = schema.get("type")

    if isinstance(schema_type, list):
        non_null = [t for t in schema_type if t != "null"]
        schema_type = non_null[0] if non_null else "string"

    type_mapping = {
        "string": str,
        "integer": int,
        "number": float,
        "boolean": bool,
        "array": list[Any],
        "object": dict[str, Any],
    }

    return type_mapping.get(schema_type, Any)


def _build_args_schema(
    tool_name: str,
    input_schema: dict,
    *,
    forbidden_args: frozenset[str] | None = None,
):
    properties = input_schema.get("properties", {})
    required = input_schema.get("required", [])
    blocked = frozenset(name.casefold() for name in (forbidden_args or ()))

    fields = {}

    for field_name, field_schema in properties.items():
        if field_name.casefold() in blocked:
            continue
        python_type = _python_type(field_schema)
        description = field_schema.get("description", "")

        if field_name in required:
            fields[field_name] = (
                python_type,
                Field(description=description),
            )
        else:
            fields[field_name] = (
                Optional[python_type],
                Field(default=None, description=description),
            )

    model_name = re.sub(r"\W+", "_", tool_name) + "Args"

    return create_model(model_name, **fields)


async def load_agent_tools(
    mcp_manager,
    server_names,
    *,
    forbidden_args: frozenset[str] | set[str] | None = None,
):
    agent_tools = []
    blocked_args = frozenset(name.casefold() for name in (forbidden_args or ()))

    for server_name in server_names:
        session = mcp_manager.sessions.get(server_name)

        if session is None:
            raise RuntimeError(
                f"MCP server '{server_name}' is not connected."
            )

        response = await session.list_tools()

        for mcp_tool in response.tools:
            tool_name = f"{server_name}__{mcp_tool.name}"

            args_schema = _build_args_schema(
                tool_name,
                mcp_tool.input_schema,
                forbidden_args=blocked_args,
            )

            async def execute_tool(
                _session=session,
                _tool_name=mcp_tool.name,
                _server_name=server_name,
                _blocked_args=blocked_args,
                **arguments,
            ):
                if _blocked_args:
                    attempted = sorted(
                        key for key, value in arguments.items()
                        if key.casefold() in _blocked_args and value is not None
                    )
                    if attempted:
                        emit(
                            "mcp.identity_arg_blocked",
                            server=_server_name,
                            tool=_tool_name,
                            blocked_fields=attempted,
                        )
                        raise ValueError(
                            "Identity parameters cannot be supplied by the model."
                        )

                arguments = {
                    key: value
                    for key, value in arguments.items()
                    if value is not None
                }

                for key in ("from_month", "to_month", "month"):
                    if key in arguments and isinstance(arguments[key], str):
                        arguments[key] = arguments[key][:7]

                timeout = get_mcp_tool_timeout_seconds()
                trace_id = new_trace_id()
                started = time.perf_counter()
                try:
                    result = await asyncio.wait_for(
                        _session.call_tool(_tool_name, arguments),
                        timeout=timeout,
                    )
                except asyncio.TimeoutError as error:
                    metrics.record(
                        f"mcp.{server_name}.{_tool_name}",
                        (time.perf_counter() - started) * 1000,
                        success=False,
                        timeout=True,
                    )
                    emit("mcp.timeout", trace_id=trace_id, server=server_name, tool=_tool_name)
                    raise TimeoutError(
                        f"MCP tool '{_tool_name}' timed out after {timeout:g} seconds."
                    ) from error
                except Exception as error:
                    metrics.record(
                        f"mcp.{server_name}.{_tool_name}",
                        (time.perf_counter() - started) * 1000,
                        success=False,
                    )
                    emit(
                        "mcp.failed",
                        trace_id=trace_id,
                        server=server_name,
                        tool=_tool_name,
                        error=type(error).__name__,
                    )
                    raise

                metrics.record(
                    f"mcp.{server_name}.{_tool_name}",
                    (time.perf_counter() - started) * 1000,
                    success=True,
                )
                emit("mcp.completed", trace_id=trace_id, server=server_name, tool=_tool_name)


                if getattr(result, "isError", False) or getattr(
                    result, "is_error", False
                ):
                    error_details = "\n".join(
                        getattr(item, "text", str(item))
                        for item in getattr(result, "content", [])
                    )

                    raise RuntimeError(
                        f"MCP tool '{_tool_name}' failed: {error_details}"
                    )

                # MCP SDK versions use both spellings. Prefer the Python SDK
                # field, but keep compatibility with JSON-shaped responses.
                structured = getattr(result, "structured_content", None)
                if structured is None:
                    structured = getattr(result, "structuredContent", None)

                if structured is not None:
                    return json.dumps(structured, default=str)

                text_content = "\n".join(
                    getattr(item, "text", str(item))
                    for item in result.content
                )
                # A valid MCP result may contain no content blocks. Return an
                # explicit, non-error value so the agent can distinguish it
                # from an exception raised above.
                return text_content if text_content else "(empty result)"

            agent_tools.append(
                StructuredTool(
                    name=tool_name,
                    description=mcp_tool.description
                    or f"Tool from {server_name} MCP server.",
                    args_schema=args_schema,
                    coroutine=execute_tool,
                )
            )

    return agent_tools
