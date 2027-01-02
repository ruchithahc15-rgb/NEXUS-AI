"""Environment-driven runtime settings for development, testing and production."""

from __future__ import annotations

from pathlib import Path
from typing import Literal

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


EnvironmentName = Literal["development", "testing", "production"]


class RuntimeSettings(BaseSettings):
    NEXUS_ENV: EnvironmentName = "development"
    NEXUS_AGENT_MAX_CONCURRENCY: int = Field(default=16, ge=1, le=256)
    NEXUS_JOB_CACHE_TTL_SECONDS: float = Field(default=3600.0, ge=1.0, le=86400.0)
    NEXUS_JOB_CACHE_MAX_ENTRIES: int = Field(default=1000, ge=1, le=100000)
    NEXUS_CACHE_TTL_SECONDS: float = Field(default=300.0, ge=0.0, le=86400.0)
    NEXUS_SESSION_TTL_SECONDS: int = Field(default=3600, ge=60, le=86400)
    NEXUS_COOKIE_SECURE: bool | None = None
    NEXUS_ALLOWED_ORIGINS: str = ""
    NEXUS_LOGIN_RATE_LIMIT_MAX_ATTEMPTS: int = Field(default=5, ge=1, le=100)
    NEXUS_LOGIN_RATE_LIMIT_WINDOW_SECONDS: int = Field(default=300, ge=10, le=3600)
    NEXUS_MCP_SCOPE_TTL_SECONDS: int = Field(default=300, ge=30, le=3600)
    NEXUS_MCP_SCOPE_SECRET: str | None = None
    NEXUS_CUSTOMER_MCP_DB_USERNAME: str = "nexus_customer_reader"
    NEXUS_CUSTOMER_MCP_DB_PASSWORD: str | None = None

    model_config = SettingsConfigDict(
        env_file=Path(__file__).resolve().parents[1] / ".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )

    @field_validator("NEXUS_ENV", mode="before")
    @classmethod
    def normalize_environment(cls, value: object) -> str:
        normalized = str(value or "development").strip().casefold()
        return normalized if normalized in {"development", "testing", "production"} else "development"


runtime_settings = RuntimeSettings()

