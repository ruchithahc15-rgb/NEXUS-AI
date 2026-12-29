import json
import logging
from types import SimpleNamespace

from backend.agents.agent_orchestrator import validate_question
from backend.observability import (
    MetricsRegistry,
    emit,
    evaluate_response_quality,
    fingerprint,
    redact,
    record_llm_usage,
)


def test_redaction_and_fingerprint_do_not_expose_input():
    secret = "api_key=super-secret-value"
    assert "super-secret-value" not in redact(secret)
    assert len(fingerprint("customer@example.com")) == 16
    assert "customer@example.com" not in fingerprint("customer@example.com")


def test_structured_event_is_json_and_excludes_sensitive_value(caplog):
    with caplog.at_level(logging.INFO, logger="nexus_ai.observability"):
        emit("test.event", trace_id="trace-1", detail="token=do-not-log", count=2)
    payload = json.loads(caplog.records[-1].message)
    assert payload["event"] == "test.event"
    assert payload["trace_id"] == "trace-1"
    assert "do-not-log" not in caplog.records[-1].message


def test_metrics_track_success_failure_timeout_tokens_and_snapshot():
    registry = MetricsRegistry()
    registry.record("agent.devops", 10, success=True, tokens=5)
    registry.record("agent.devops", 20, success=False, timeout=True)
    snapshot = registry.snapshot()["agent.devops"]
    assert snapshot["count"] == 2
    assert snapshot["successes"] == 1
    assert snapshot["failures"] == 1
    assert snapshot["timeouts"] == 1
    assert snapshot["tokens"] == 5
    assert snapshot["average_latency_ms"] == 15.0


def test_llm_usage_records_provider_supplied_cost_without_logging_metadata():
    class Response:
        usage_metadata = {"input_tokens": 3, "output_tokens": 2, "estimated_cost": 0.004}
        response_metadata = {}

    # The production registry is intentionally global; use it only for this
    # focused assertion and clear it afterward so tests remain isolated.
    from backend.observability import metrics

    metrics.reset()
    try:
        record_llm_usage("google", Response())
        item = metrics.snapshot()["llm_usage.google"]
        assert item["tokens"] == 5
        assert item["estimated_cost"] == 0.004
    finally:
        metrics.reset()


def test_response_quality_is_conservative_and_non_factual():
    quality = evaluate_response_quality("Workflow discovery returned a valid empty result.")
    assert quality["grounding_checked"] is True
    assert "contains_uncertainty_or_failure_language" in quality["flags"]
    assert quality["score"] < 1.0


def test_input_validation_rejects_control_characters():
    assert validate_question("normal\x00question")
    assert validate_question("normal question") is None
