from __future__ import annotations

from types import SimpleNamespace
from typing import Any


def mcp_result(payload: Any = None, *, error: bool = False):
    """Create the minimal MCP result shape used by the adapter tests."""
    return SimpleNamespace(
        is_error=error,
        isError=error,
        structured_content=payload,
        structuredContent=payload,
        content=[],
    )


def tool(name: str, *, description: str = "read-only fixture", schema: dict[str, Any] | None = None):
    return SimpleNamespace(name=name, description=description, inputSchema=schema or {"type": "object"})
