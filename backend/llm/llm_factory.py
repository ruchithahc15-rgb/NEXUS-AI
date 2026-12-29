from langchain_openai import ChatOpenAI
from langchain_google_genai import ChatGoogleGenerativeAI
from langchain_anthropic import ChatAnthropic

from backend.llm.llm_config import llm_settings


class LLMConfigurationError(ValueError):
    """A safe, actionable error for an incompletely configured provider."""


def _require_api_key(provider: str, api_key: str | None) -> str:
    if not api_key or not api_key.strip():
        raise LLMConfigurationError(
            f"{provider} is configured but its API key is missing. "
            f"Set {provider.upper()}_API_KEY in the environment or .env."
        )
    # dotenv normally removes surrounding quotes, but process-level values
    # can still contain accidental spaces or newlines. Never log this value.
    return api_key.strip()


def create_llm(provider: str, model: str | None = None):
    """Create a chat model for the requested provider."""

    provider = provider.strip().lower()

    if provider == "openai":
        return ChatOpenAI(
            model=llm_settings.OPENAI_MODEL,
            temperature=llm_settings.LLM_TEMPERATURE,
            max_tokens=llm_settings.LLM_MAX_TOKENS,
            api_key=_require_api_key("openai", llm_settings.OPENAI_API_KEY),
        )

    if provider == "google":
        return ChatGoogleGenerativeAI(
            model=model or llm_settings.GOOGLE_MODEL,
            temperature=llm_settings.LLM_TEMPERATURE,
            max_output_tokens=llm_settings.LLM_MAX_TOKENS,
            google_api_key=_require_api_key("google", llm_settings.GOOGLE_API_KEY),
        )

    if provider == "anthropic":
        return ChatAnthropic(
            model=llm_settings.ANTHROPIC_MODEL,
            temperature=llm_settings.LLM_TEMPERATURE,
            max_tokens=llm_settings.LLM_MAX_TOKENS,
            api_key=_require_api_key(
                "anthropic", llm_settings.ANTHROPIC_API_KEY
            ),
        )

    raise ValueError(f"Unsupported LLM provider: {provider}")
