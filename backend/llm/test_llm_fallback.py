
import asyncio
from unittest.mock import AsyncMock, patch, MagicMock

import pytest

import openai

from backend.llm.llm_fallback import (
    LLMFallbackError,
    ainvoke_with_fallback,
    invoke_with_fallback,
)
from backend.llm.llm_config import LLMSettings


def test_fallback_from_openai_to_gemini():
    """Verify Gemini is used when OpenAI fails."""

    mock_gemini = MagicMock()
    mock_gemini.invoke.return_value.content = "Gemini response"

    with (
        patch(
            "backend.llm.llm_fallback.create_llm",
            side_effect=[
                openai.APIConnectionError(request=MagicMock()),
                mock_gemini,
            ],
        ) as mock_factory,
        patch(
            "backend.llm.llm_fallback.llm_settings"
        ) as mock_settings,
    ):
        mock_settings.provider_priority = ["openai", "google"]

        response = invoke_with_fallback("Hello!")

    assert response.content == "Gemini response"
    assert mock_factory.call_count == 2


def test_fallback_from_openai_and_gemini_to_claude():
    """Verify Claude is used when OpenAI and Gemini fail."""

    mock_claude = MagicMock()
    mock_claude.invoke.return_value.content = "Claude response"

    with (
        patch(
            "backend.llm.llm_fallback.create_llm",
            side_effect=[
                openai.APIConnectionError(request=MagicMock()),
                openai.RateLimitError(
                    message="Rate limited",
                    response=MagicMock(),
                    body=None,
                ),
                mock_claude,
            ],
        ) as mock_factory,
        patch(
            "backend.llm.llm_fallback.llm_settings"
        ) as mock_settings,
    ):
        mock_settings.provider_priority = [
            "openai",
            "google",
            "anthropic",
        ]

        response = invoke_with_fallback("Hello!")

    assert response.content == "Claude response"
    assert mock_factory.call_count == 3


def test_non_provider_error_does_not_trigger_fallback():
    """Verify programming errors are not treated as provider failures."""

    with (
        patch(
            "backend.llm.llm_fallback.create_llm",
            side_effect=ValueError("Invalid configuration"),
        ) as mock_factory,
        patch(
            "backend.llm.llm_fallback.llm_settings"
        ) as mock_settings,
    ):
        mock_settings.provider_priority = ["openai", "google"]

        try:
            invoke_with_fallback("Hello!")
            assert False, "Expected ValueError"
        except ValueError as error:
            assert str(error) == "Invalid configuration"

    assert mock_factory.call_count == 1

def test_google_rate_limit_triggers_openai_fallback(monkeypatch):
    from unittest.mock import MagicMock
    from langchain_google_genai.chat_models import GoogleGenerativeAIError
    from backend.llm import llm_fallback

    google_model = MagicMock()
    openai_model = MagicMock()

    google_model.invoke.side_effect = GoogleGenerativeAIError(
        "Google quota exceeded"
    )
    openai_model.invoke.return_value = "OpenAI response"

    monkeypatch.setattr(
        llm_fallback,
        "create_llm",
        lambda provider, model=None: {
            "google": google_model,
            "openai": openai_model,
        }[provider],
    )
    monkeypatch.setattr(
        llm_fallback.llm_settings,
        "GOOGLE_MODELS",
        ["gemini-3.5-flash-lite"],
    )

    result = llm_fallback.invoke_with_fallback(["Test message"])

    assert result == "OpenAI response"
    google_model.invoke.assert_called_once()
    openai_model.invoke.assert_called_once()


def test_tools_are_bound_before_sync_invocation():
    model = MagicMock()
    bound_model = MagicMock()
    model.bind_tools.return_value = bound_model
    bound_model.invoke.return_value = "response"

    with (
        patch("backend.llm.llm_fallback.create_llm", return_value=model),
        patch("backend.llm.llm_fallback.llm_settings") as settings,
    ):
        settings.provider_priority = ["openai"]
        assert invoke_with_fallback("Hello", tools=[object()]) == "response"

    model.bind_tools.assert_called_once()
    bound_model.invoke.assert_called_once_with("Hello")


def test_async_fallback_binds_tools_and_tries_next_provider():
    first = MagicMock()
    second = MagicMock()
    first_bound = MagicMock()
    second_bound = MagicMock()
    first.bind_tools.return_value = first_bound
    second.bind_tools.return_value = second_bound
    first_bound.ainvoke = AsyncMock(side_effect=openai.RateLimitError(
        message="Rate limited", response=MagicMock(), body=None
    ))
    second_bound.ainvoke = AsyncMock(return_value="async response")

    with (
        patch(
            "backend.llm.llm_fallback.create_llm",
            side_effect=[first, second],
        ),
        patch("backend.llm.llm_fallback.llm_settings") as settings,
    ):
        settings.provider_priority = ["openai", "google"]
        result = asyncio.run(ainvoke_with_fallback("Hello", tools=[object()]))

    assert result == "async response"
    first.bind_tools.assert_called_once()
    second.bind_tools.assert_called_once()


def test_all_failures_include_provider_and_safe_details():
    with (
        patch(
            "backend.llm.llm_fallback.create_llm",
            side_effect=[
                openai.AuthenticationError(
                    message="api_key=secret-value", response=MagicMock(), body=None
                ),
                openai.APIConnectionError(request=MagicMock()),
            ],
        ),
        patch("backend.llm.llm_fallback.llm_settings") as settings,
    ):
        settings.provider_priority = ["openai", "google"]
        with pytest.raises(LLMFallbackError) as raised:
            invoke_with_fallback("Hello")

    message = str(raised.value)
    assert "openai" in message
    assert "google" in message
    assert "secret-value" not in message


def test_invalid_input_error_does_not_fallback():
    first = MagicMock()
    first.invoke.side_effect = ValueError("malformed application input")

    with (
        patch("backend.llm.llm_fallback.create_llm", return_value=first),
        patch("backend.llm.llm_fallback.llm_settings") as settings,
    ):
        settings.provider_priority = ["openai", "google"]
        with pytest.raises(ValueError, match="malformed application input"):
            invoke_with_fallback("Hello")


def test_gemini_model_fallback_precedes_openai():
    first_gemini = MagicMock()
    second_gemini = MagicMock()
    openai_model = MagicMock()
    first_gemini.invoke.side_effect = openai.RateLimitError(
        message="Gemini quota exceeded", response=MagicMock(), body=None
    )
    second_gemini.invoke.return_value = "second Gemini response"

    with (
        patch(
            "backend.llm.llm_fallback.create_llm",
            side_effect=[first_gemini, second_gemini, openai_model],
        ) as factory,
        patch("backend.llm.llm_fallback.llm_settings") as settings,
    ):
        settings.provider_priority = ["google", "openai"]
        settings.google_model_priority = [
            "gemini-primary", "gemini-secondary", "gemini-secondary"
        ]
        assert invoke_with_fallback("Hello") == "second Gemini response"

    assert [call.args for call in factory.call_args_list] == [
        ("google",), ("google",),
    ]
    assert [call.kwargs["model"] for call in factory.call_args_list] == [
        "gemini-primary", "gemini-secondary",
    ]


def test_gemini_429_quota_error_falls_back_to_next_gemini_model():
    from langchain_google_genai.chat_models import GoogleGenerativeAIError

    first_gemini = MagicMock()
    second_gemini = MagicMock()
    first_gemini.invoke.side_effect = GoogleGenerativeAIError(
        "429 RESOURCE_EXHAUSTED: quota exceeded"
    )
    second_gemini.invoke.return_value = "second Gemini response"

    with (
        patch(
            "backend.llm.llm_fallback.create_llm",
            side_effect=[first_gemini, second_gemini],
        ) as factory,
        patch("backend.llm.llm_fallback.llm_settings") as settings,
    ):
        settings.provider_priority = ["google", "openai"]
        settings.google_model_priority = [
            "gemini-primary", "gemini-secondary"
        ]

        result = invoke_with_fallback("Hello")

    assert result == "second Gemini response"
    assert [call.kwargs["model"] for call in factory.call_args_list] == [
        "gemini-primary", "gemini-secondary"
    ]
    first_gemini.invoke.assert_called_once_with("Hello")
    second_gemini.invoke.assert_called_once_with("Hello")


def test_gemini_models_exhaust_before_provider_fallback():
    first_gemini = MagicMock()
    second_gemini = MagicMock()
    openai_model = MagicMock()
    first_gemini.invoke.side_effect = openai.RateLimitError(
        message="429 RESOURCE_EXHAUSTED", response=MagicMock(), body=None
    )
    second_gemini.invoke.side_effect = openai.APIConnectionError(
        request=MagicMock()
    )
    openai_model.invoke.return_value = "OpenAI response"

    with (
        patch(
            "backend.llm.llm_fallback.create_llm",
            side_effect=[first_gemini, second_gemini, openai_model],
        ) as factory,
        patch("backend.llm.llm_fallback.llm_settings") as settings,
    ):
        settings.provider_priority = ["google", "openai"]
        settings.google_model_priority = ["gemini-primary", "gemini-secondary"]
        assert invoke_with_fallback("Hello") == "OpenAI response"

    assert factory.call_count == 3


def test_gemini_models_have_defaults_and_preserve_legacy_model_setting():
    settings = LLMSettings(_env_file=None)

    assert settings.GOOGLE_MODELS == [
        "gemini-3.5-flash-lite", "gemini-3.8-flash"
    ]
    assert settings.google_model_priority == [
        "gemini-3.5-flash-lite", "gemini-3.8-flash"
    ]

    legacy_settings = LLMSettings(
        _env_file=None,
        GOOGLE_MODEL="legacy-gemini-model",
    )
    assert legacy_settings.google_model_priority == ["legacy-gemini-model"]


def test_google_models_parses_and_trims_comma_separated_values():
    settings = LLMSettings(
        _env_file=None,
        GOOGLE_MODELS=" gemini-one, gemini-two , gemini-one ",
    )

    assert settings.GOOGLE_MODELS == [
        "gemini-one", "gemini-two", "gemini-one"
    ]
    assert settings.google_model_priority == ["gemini-one", "gemini-two"]
