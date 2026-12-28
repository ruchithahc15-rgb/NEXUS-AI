from pydantic_settings import BaseSettings, SettingsConfigDict


class LLMSettings(BaseSettings):
    # Provider priority
    LLM_PROVIDERS: str = "google"
    GOOGLE_API_KEY: str | None = None

    # Model names
    OPENAI_MODEL: str = "gpt-4.1-mini"
    GOOGLE_MODEL: str = "gemini-3.5-flash-lite"
    ANTHROPIC_MODEL: str = "claude-sonnet-4-5"

    # Generation settings
    LLM_TEMPERATURE: float = 0.0
    LLM_MAX_TOKENS: int = 2048

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    @property
    def provider_priority(self) -> list[str]:
        return [
            provider.strip().lower()
            for provider in self.LLM_PROVIDERS.split(",")
            if provider.strip()
        ]


llm_settings = LLMSettings()