
from langchain_openai import ChatOpenAI
from langchain_google_genai import ChatGoogleGenerativeAI
from langchain_anthropic import ChatAnthropic

from backend.llm.llm_config import llm_settings


def create_llm(provider: str):
    """Create a chat model for the requested provider."""

    provider = provider.strip().lower()

    if provider == "openai":
        return ChatOpenAI(
            model=llm_settings.OPENAI_MODEL,
            temperature=llm_settings.LLM_TEMPERATURE,
            max_tokens=llm_settings.LLM_MAX_TOKENS,
        )

    if provider == "google":
        return ChatGoogleGenerativeAI(
            model=llm_settings.GOOGLE_MODEL,
            temperature=llm_settings.LLM_TEMPERATURE,
            max_output_tokens=llm_settings.LLM_MAX_TOKENS,
            google_api_key=llm_settings.GOOGLE_API_KEY,
        )

    if provider == "anthropic":
        return ChatAnthropic(
            model=llm_settings.ANTHROPIC_MODEL,
            temperature=llm_settings.LLM_TEMPERATURE,
            max_tokens=llm_settings.LLM_MAX_TOKENS,
        )

    raise ValueError(f"Unsupported LLM provider: {provider}")
