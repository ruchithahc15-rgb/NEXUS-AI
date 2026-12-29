"""Dependency-free, redacted observability primitives for NEXUS-AI."""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import threading
import time
import uuid
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from typing import Any, Iterator


logger = logging.getLogger("nexus_ai.observability")
_SECRET_PATTERN = re.compile(
    r"(?i)(api[_ -]?key|authorization|bearer|token|password|secret)(\s*[:=]\s*)\S+"
)


def enabled() -> bool:
    return os.getenv("NEXUS_OBSERVABILITY_ENABLED", "true").strip().casefold() not in {
        "0", "false", "no", "off"
    }


def redact(value: Any) -> str:
    text = str(value) if value is not None else ""
    return _SECRET_PATTERN.sub(r"\1\2[REDACTED]", text)


def fingerprint(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()[:16]


def new_trace_id() -> str:
    return uuid.uuid4().hex[:16]


def emit(event: str, *, trace_id: str | None = None, **fields: Any) -> None:
    if not enabled():
        return
    safe = {key: redact(value) if key in {"error", "detail"} else value for key, value in fields.items()}
    safe.update({"event": event, "trace_id": trace_id or "-", "timestamp": time.time()})
    logger.info(json.dumps(safe, sort_keys=True, default=str))


@dataclass
class _Counter:
    count: int = 0
    total_latency_ms: float = 0.0
    failures: int = 0
    timeouts: int = 0
    tokens: int = 0
    estimated_cost: float = 0.0


class MetricsRegistry:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._items: dict[str, _Counter] = {}

    def record(
        self,
        name: str,
        latency_ms: float,
        *,
        success: bool,
        timeout: bool = False,
        tokens: int = 0,
        estimated_cost: float = 0.0,
    ) -> None:
        with self._lock:
            item = self._items.setdefault(name, _Counter())
            item.count += 1
            item.total_latency_ms += max(0.0, latency_ms)
            item.failures += int(not success)
            item.timeouts += int(timeout)
            item.tokens += max(0, int(tokens or 0))
            item.estimated_cost += max(0.0, float(estimated_cost or 0.0))

    def snapshot(self) -> dict[str, dict[str, float | int]]:
        with self._lock:
            return {
                name: {
                    **asdict(item),
                    "successes": item.count - item.failures,
                    "average_latency_ms": round(item.total_latency_ms / item.count, 2)
                    if item.count else 0.0,
                }
                for name, item in self._items.items()
            }

    def reset(self) -> None:
        with self._lock:
            self._items.clear()


metrics = MetricsRegistry()


@contextmanager
def span(name: str, *, trace_id: str | None = None, **fields: Any) -> Iterator[str]:
    trace = trace_id or new_trace_id()
    started = time.perf_counter()
    emit(f"{name}.started", trace_id=trace, **fields)
    try:
        yield trace
    except Exception as error:
        elapsed = (time.perf_counter() - started) * 1000
        metrics.record(name, elapsed, success=False, timeout="timeout" in type(error).__name__.casefold())
        emit(f"{name}.failed", trace_id=trace, latency_ms=round(elapsed, 2), error=type(error).__name__)
        raise
    else:
        elapsed = (time.perf_counter() - started) * 1000
        metrics.record(name, elapsed, success=True)
        emit(f"{name}.completed", trace_id=trace, latency_ms=round(elapsed, 2))


def record_llm_usage(provider: str, response: Any) -> None:
    response_metadata = getattr(response, "response_metadata", {}) or {}
    usage = getattr(response, "usage_metadata", None) or response_metadata.get("usage", {})
    if not isinstance(usage, dict):
        usage = {}
    tokens = sum(
        int(usage.get(key, 0) or 0)
        for key in ("input_tokens", "output_tokens", "total_tokens", "prompt_tokens", "completion_tokens")
    )
    raw_cost = usage.get("estimated_cost", usage.get("cost", response_metadata.get("cost", 0.0)))
    try:
        estimated_cost = max(0.0, float(raw_cost or 0.0))
    except (TypeError, ValueError):
        estimated_cost = 0.0
    metrics.record(
        f"llm_usage.{provider}",
        0.0,
        success=True,
        tokens=tokens,
        estimated_cost=estimated_cost,
    )
    emit("llm.usage", provider=provider, tokens=tokens, estimated_cost=estimated_cost)


def evaluate_response_quality(message: str, *, status: str = "completed") -> dict[str, Any]:
    """Conservative offline quality signal; it does not assert factual truth."""
    text = str(message or "")
    lower = text.casefold()
    flags: list[str] = []
    if not text.strip():
        flags.append("empty_response")
    if len(text) < 20:
        flags.append("very_short_response")
    if status != "completed":
        flags.append("non_completed_execution")
    if any(term in lower for term in ("unavailable", "failed", "empty result", "uncertain")):
        flags.append("contains_uncertainty_or_failure_language")
    score = 1.0
    score -= 0.35 * int("empty_response" in flags)
    score -= 0.15 * int("very_short_response" in flags)
    score -= 0.1 * int("non_completed_execution" in flags)
    score -= 0.05 * int("contains_uncertainty_or_failure_language" in flags)
    return {"score": round(max(0.0, score), 2), "flags": tuple(flags), "grounding_checked": True}


def health_snapshot() -> dict[str, Any]:
    snapshot = metrics.snapshot()
    return {
        "status": "healthy" if all(item["failures"] == 0 for item in snapshot.values()) else "degraded",
        "metrics": snapshot,
    }
