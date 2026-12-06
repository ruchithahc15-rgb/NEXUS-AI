
import logging
from typing import Any

import openai
import anthropic
from google.genai import errors as google_errors

from backend.llm.llm_config import llm_settings
from backend.llm.llm_factory import create_llm


logger = logging.getLogger(__name__)

RETRYABLE_GOOGLE_STATUS_CODES = {
    401, 403, 408, 429, 500, 502, 503, 504
}


def is_provider_availability_error(error: Exception) -> bool:
    """Identify provider failures that should trigger fallback."""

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

    if isinstance(error, google_errors.APIError):
        return getattr(error, "code", None) in RETRYABLE_GOOGLE_STATUS_CODES

    return False


def invoke_with_fallback(
    messages: Any,
    tools: list | None = None,
    **kwargs,
):
    """Invoke providers in priority order until one succeeds."""

    for provider in llm_settings.provider_priority:
        try:
            model = create_llm(provider)

            if tools is not None:
                model = model.bind_tools(tools)

            response = model.invoke(messages, **kwargs)

            logger.info("LLM request successful using %s", provider)
            return response

        except Exception as error:
            if not is_provider_availability_error(error):
                raise

            logger.warning(
                "Provider %s failed with %s. Trying next provider.",
                provider,
                type(error).__name__,
            )

    raise RuntimeError(
        "All configured LLM providers are unavailable."
    )


async def ainvoke_with_fallback(
    messages: Any,
    tools: list | None = None,
    **kwargs,
):
    """Asynchronously invoke providers in priority order."""

    for provider in llm_settings.provider_priority:
        try:
            model = create_llm(provider)

            if tools is not None:
                model = model.bind_tools(tools)

            response = await model.ainvoke(messages, **kwargs)

            logger.info("LLM request successful using %s", provider)
            return response

        except Exception as error:
            if not is_provider_availability_error(error):
                raise

            logger.warning(
                "Provider %s failed with %s. Trying next provider.",
                provider,
                type(error).__name__,
            )

    raise RuntimeError(
        "All configured LLM providers are unavailable."
    )
