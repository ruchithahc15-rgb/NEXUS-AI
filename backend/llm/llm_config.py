from pathlib import Path

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


DEFAULT_GOOGLE_MODEL = "gemini-3.5-flash-lite"
DEFAULT_GOOGLE_MODELS = [DEFAULT_GOOGLE_MODEL, "gemini-3.8-flash"]


class LLMSettings(BaseSettings):
    # Provider priority
    LLM_PROVIDERS: str = "google"
    GOOGLE_API_KEY: str | None = None
    OPENAI_API_KEY: str | None = None
    ANTHROPIC_API_KEY: str | None = None

    # Model names
    OPENAI_MODEL: str = "gpt-4.1-mini"
    GOOGLE_MODEL: str = DEFAULT_GOOGLE_MODEL
    # Comma-separated Gemini model priority. GOOGLE_MODEL remains supported
    # for existing deployments and overrides the default list when a legacy
    # GOOGLE_MODEL value is supplied without GOOGLE_MODELS.
    GOOGLE_MODELS: list[str] = Field(
        default_factory=lambda: list(DEFAULT_GOOGLE_MODELS)
    )
    ANTHROPIC_MODEL: str = "claude-sonnet-4-5"

    # Generation settings
    LLM_TEMPERATURE: float = 0.0
    LLM_MAX_TOKENS: int = 2048

    model_config = SettingsConfigDict(
        # Resolve the repository .env independently of the process working
        # directory. Explicit process environment variables still take
        # precedence over values in this file.
        env_file=Path(__file__).resolve().parents[2] / ".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )

    @field_validator("GOOGLE_MODELS", mode="before")
    @classmethod
    def parse_google_models(cls, value: object) -> object:
        """Accept comma-separated .env values and normalize model IDs."""
        if isinstance(value, str):
            return [model.strip() for model in value.split(",") if model.strip()]
        if isinstance(value, (list, tuple)):
            return [str(model).strip() for model in value if str(model).strip()]
        return value

    @property
    def provider_priority(self) -> list[str]:
        return [
            provider.strip().lower()
            for provider in self.LLM_PROVIDERS.split(",")
            if provider.strip()
        ]

    @property
    def google_model_priority(self) -> list[str]:
        """Return unique Gemini models in configured order."""
        configured = self.GOOGLE_MODELS
        if (
            configured == DEFAULT_GOOGLE_MODELS
            and self.GOOGLE_MODEL != DEFAULT_GOOGLE_MODEL
        ):
            configured = [self.GOOGLE_MODEL]
        models: list[str] = []
        for model in configured:
            model = model.strip()
            if model and model not in models:
                models.append(model)
        return models


llm_settings = LLMSettings()
