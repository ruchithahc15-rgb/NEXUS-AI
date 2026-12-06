
from unittest.mock import patch, MagicMock

import openai

from backend.llm.llm_fallback import invoke_with_fallback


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
