"""Shared bounded execution and cleanup helpers for agent graphs."""

from __future__ import annotations

import asyncio
import logging
import os
import time
from collections.abc import Awaitable, Callable
from typing import Any

from backend.observability import emit, metrics, new_trace_id


DEFAULT_AGENT_TIMEOUT_SECONDS = 300.0
DEFAULT_MCP_TOOL_TIMEOUT_SECONDS = 60.0
DEFAULT_CLEANUP_TIMEOUT_SECONDS = 10.0

logger = logging.getLogger(__name__)


class AgentExecutionTimeoutError(TimeoutError):
    """Raised when an agent exceeds its configured overall deadline."""


def _configured_timeout(name: str, default: float) -> float:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    try:
        value = float(raw)
    except ValueError:
        return default
    return value if value > 0 else default


def get_agent_execution_timeout_seconds() -> float:
    return _configured_timeout(
        "NEXUS_AGENT_TIMEOUT_SECONDS", DEFAULT_AGENT_TIMEOUT_SECONDS
    )


def get_mcp_tool_timeout_seconds() -> float:
    return _configured_timeout(
        "NEXUS_MCP_TOOL_TIMEOUT_SECONDS", DEFAULT_MCP_TOOL_TIMEOUT_SECONDS
    )


async def disconnect_manager_safely(manager: Any) -> None:
    """Disconnect without masking the original agent error or cancellation."""
    cleanup_timeout = _configured_timeout(
        "NEXUS_AGENT_CLEANUP_TIMEOUT_SECONDS",
        DEFAULT_CLEANUP_TIMEOUT_SECONDS,
    )
    current_task = asyncio.current_task()
    cancellation_requested = False
    try:
        async with asyncio.timeout(cleanup_timeout):
            await manager.disconnect()
    except asyncio.CancelledError:
        # MCP/AnyIO cancel scopes must be exited in the task that entered them.
        # Clear the cancellation long enough to finish same-task cleanup, then
        # restore it for the caller.
        cancellation_requested = True
        if current_task is not None:
            current_task.uncancel()
        try:
            async with asyncio.timeout(cleanup_timeout):
                await manager.disconnect()
        except asyncio.TimeoutError:
            logger.warning("MCP manager cleanup timed out after cancellation")
        except Exception:
            logger.warning("MCP manager cleanup failed after cancellation", exc_info=True)
        finally:
            if current_task is not None:
                current_task.cancel()
        if cancellation_requested:
            raise
    except asyncio.TimeoutError:
        logger.warning("MCP manager cleanup timed out after %s seconds", cleanup_timeout)
    except Exception:
        logger.warning("MCP manager cleanup failed", exc_info=True)


async def run_agent_graph(
    build_graph: Awaitable[tuple[Any, Any]],
    state: dict[str, Any],
    agent_name: str,
) -> Any:
    """Build and invoke an agent graph under one overall deadline."""
    timeout = get_agent_execution_timeout_seconds()
    deadline = asyncio.get_running_loop().time() + timeout
    manager = None
    trace_id = new_trace_id()
    started = time.perf_counter()
    completed = False
    timed_out = False
    emit("agent.started", trace_id=trace_id, agent=agent_name)

    try:
        try:
            graph, manager = await asyncio.wait_for(build_graph, timeout=timeout)
        except asyncio.TimeoutError as error:
            raise AgentExecutionTimeoutError(
                f"{agent_name} agent timed out during initialization "
                f"after {timeout:g} seconds."
            ) from error

        remaining = deadline - asyncio.get_running_loop().time()
        if remaining <= 0:
            raise AgentExecutionTimeoutError(
                f"{agent_name} agent timed out before invocation "
                f"after {timeout:g} seconds."
            )

        try:
            result = await asyncio.wait_for(graph.ainvoke(state), timeout=remaining)
            completed = True
            return result
        except asyncio.TimeoutError as error:
            timed_out = True
            raise AgentExecutionTimeoutError(
                f"{agent_name} agent timed out during execution "
                f"after {timeout:g} seconds."
            ) from error
    finally:
        if manager is not None:
            await disconnect_manager_safely(manager)
        latency_ms = (time.perf_counter() - started) * 1000
        metrics.record(
            f"agent.{agent_name.casefold().replace(' ', '_')}",
            latency_ms,
            success=completed,
            timeout=timed_out,
        )
        emit(
            "agent.completed" if completed else "agent.failed",
            trace_id=trace_id,
            agent=agent_name,
            latency_ms=round(latency_ms, 2),
            timeout=timed_out,
        )
