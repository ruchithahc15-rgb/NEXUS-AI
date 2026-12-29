
import logging
import re
import time
from typing import Any

import openai
import anthropic
from google.genai import errors as google_errors
from langchain_google_genai.chat_models import GoogleGenerativeAIError

from backend.llm.llm_config import llm_settings
from backend.llm.llm_factory import LLMConfigurationError, create_llm
from backend.observability import emit, metrics, new_trace_id, record_llm_usage


logger = logging.getLogger(__name__)

RETRYABLE_GOOGLE_STATUS_CODES = {
    401, 403, 408, 429, 500, 502, 503, 504
}
RETRYABLE_HTTP_STATUS_CODES = {401, 403, 408, 409, 429, 500, 502, 503, 504}
_SECRET_PATTERN = re.compile(
    r"(?i)(api[_ -]?key|authorization|bearer|token|password)(\s*[:=]\s*)([^\s,;]+)"
)


def _safe_error_message(error: Exception) -> str:
    """Return useful diagnostics with credential-shaped values redacted."""
    message = str(error) or type(error).__name__
    for field in ("GOOGLE_API_KEY", "OPENAI_API_KEY", "ANTHROPIC_API_KEY"):
        value = getattr(llm_settings, field, None)
        if isinstance(value, str) and value:
            message = message.replace(value, "[REDACTED]")
    return _SECRET_PATTERN.sub(r"\1\2[REDACTED]", message)


class LLMFallbackError(RuntimeError):
    """Raised after every configured provider has failed."""

    def __init__(self, failures: list[tuple[str, Exception]]):
        self.failures = failures
        summary = "; ".join(
            f"{provider}: {type(error).__name__}: {_safe_error_message(error)}"
            for provider, error in failures
        )
        super().__init__(
            "All configured LLM providers are unavailable. "
            f"Provider failures: {summary or 'none'}"
        )


def _google_models() -> list[str | None]:
    """Read Gemini model priority while remaining compatible with mocked settings."""
    configured = getattr(llm_settings, "google_model_priority", None)
    if isinstance(configured, list) and configured:
        return configured

    model = getattr(llm_settings, "GOOGLE_MODEL", None)
    return [model] if isinstance(model, str) and model.strip() else [None]


def _configured_attempts() -> list[tuple[str, str | None]]:
    """Expand Google into model attempts without duplicating model IDs."""
    attempts: list[tuple[str, str | None]] = []
    seen_google_models: set[str] = set()
    for provider in llm_settings.provider_priority:
        if provider == "google":
            for model in _google_models():
                if model is not None:
                    model = model.strip()
                    if not model or model in seen_google_models:
                        continue
                    seen_google_models.add(model)
                attempts.append((provider, model))
        else:
            attempts.append((provider, None))
    return attempts


def is_provider_availability_error(error: Exception) -> bool:
    """Identify provider failures that should trigger fallback."""
    if isinstance(error, LLMConfigurationError):
        return True

    if isinstance(
        error,
        (
            openai.AuthenticationError,
            openai.RateLimitError,
            openai.APIConnectionError,
            openai.APITimeoutError,
            openai.InternalServerError,
            anthropic.AuthenticationError,
            anthropic.RateLimitError,
            anthropic.APIConnectionError,
            anthropic.InternalServerError,
        ),
    ):
        return True

    if isinstance(error, (openai.APIStatusError, anthropic.APIStatusError)):
        return getattr(error, "status_code", None) in RETRYABLE_HTTP_STATUS_CODES

    if isinstance(error, GoogleGenerativeAIError):
        status = getattr(error, "status_code", None)
        if status is None:
            status = getattr(error, "code", None)
        if status in RETRYABLE_GOOGLE_STATUS_CODES:
            return True
        message = str(error).lower()
        return any(
            term in message
            for term in (
                "rate limit", "quota", "authentication", "unauthorized",
                "unavailable", "timed out", "timeout", "temporarily",
                "resource exhausted", "resource_exhausted", "429", "503",
            )
        )

    if isinstance(error, google_errors.APIError):
        code = getattr(error, "code", None)
        return code in RETRYABLE_GOOGLE_STATUS_CODES or str(code).upper() in {
            "RESOURCE_EXHAUSTED", "UNAVAILABLE", "UNAUTHENTICATED",
            "PERMISSION_DENIED",
        }

    return False


def invoke_with_fallback(
    messages: Any,
    tools: list | None = None,
    **kwargs,
):
    """Invoke providers in priority order until one succeeds."""

    failures: list[tuple[str, Exception]] = []
    for provider, model_id in _configured_attempts():
        started = time.perf_counter()
        trace_id = new_trace_id()
        try:
            model = create_llm(provider, model=model_id)

            if tools is not None:
                model = model.bind_tools(tools)

            response = model.invoke(messages, **kwargs)

            logger.info(
                "LLM request successful using %s%s",
                provider,
                f" ({model_id})" if model_id else "",
            )
            metrics.record(
                f"llm.{provider}", (time.perf_counter() - started) * 1000, success=True
            )
            record_llm_usage(provider, response)
            emit("llm.completed", trace_id=trace_id, provider=provider, model=model_id or "default")
            return response

        except Exception as error:
            if not is_provider_availability_error(error):
                raise

            failure_label = f"{provider} ({model_id})" if model_id else provider
            failures.append((failure_label, error))
            metrics.record(
                f"llm.{provider}", (time.perf_counter() - started) * 1000, success=False,
                timeout="timeout" in type(error).__name__.casefold(),
            )
            emit("llm.failed", trace_id=trace_id, provider=provider, model=model_id or "default", error=type(error).__name__)

            logger.warning(
                "Provider %s%s failed with %s: %s. Trying next configured model/provider.",
                provider,
                f" ({model_id})" if model_id else "",
                type(error).__name__,
                _safe_error_message(error),
            )

    raise LLMFallbackError(failures)


async def ainvoke_with_fallback(
    messages: Any,
    tools: list | None = None,
    **kwargs,
):
    """Asynchronously invoke providers in priority order."""

    failures: list[tuple[str, Exception]] = []
    for provider, model_id in _configured_attempts():
        started = time.perf_counter()
        trace_id = new_trace_id()
        try:
            model = create_llm(provider, model=model_id)

            if tools is not None:
                model = model.bind_tools(tools)

            response = await model.ainvoke(messages, **kwargs)

            logger.info(
                "LLM request successful using %s%s",
                provider,
                f" ({model_id})" if model_id else "",
            )
            metrics.record(
                f"llm.{provider}", (time.perf_counter() - started) * 1000, success=True
            )
            record_llm_usage(provider, response)
            emit("llm.completed", trace_id=trace_id, provider=provider, model=model_id or "default")
            return response

        except Exception as error:
            if not is_provider_availability_error(error):
                raise

            failure_label = f"{provider} ({model_id})" if model_id else provider
            failures.append((failure_label, error))
            metrics.record(
                f"llm.{provider}", (time.perf_counter() - started) * 1000, success=False,
                timeout="timeout" in type(error).__name__.casefold(),
            )
            emit("llm.failed", trace_id=trace_id, provider=provider, model=model_id or "default", error=type(error).__name__)

            logger.warning(
                "Provider %s%s failed with %s: %s. Trying next configured model/provider.",
                provider,
                f" ({model_id})" if model_id else "",
                type(error).__name__,
                _safe_error_message(error),
            )

    raise LLMFallbackError(failures)
