import os
from pathlib import Path
from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy import create_engine
from sqlalchemy.engine import URL


class Settings(BaseSettings):
    nexus_db_password: str
    nexus_db_username: str = "postgres"
    nexus_db_host: str = "localhost"
    nexus_db_port: int = 5432
    nexus_db_name: str = "nexus_ai"
    nexus_db_pool_size: int = 5
    nexus_db_max_overflow: int = 10
    nexus_db_pool_timeout: int = 30
    nexus_db_pool_recycle: int = 1800

    model_config = SettingsConfigDict(
        env_file=Path(__file__).resolve().parents[1] / ".env",
        env_file_encoding="utf-8",
        extra="ignore"
    )


settings = Settings()

DB_CONFIG = {
    "username": settings.nexus_db_username,
    "password": settings.nexus_db_password,
    "host": settings.nexus_db_host,
    "port": settings.nexus_db_port,
    "database": settings.nexus_db_name,
}

database_url = URL.create(
    drivername="postgresql+psycopg2",
    username=DB_CONFIG["username"],
    password=DB_CONFIG["password"],
    host=DB_CONFIG["host"],
    port=DB_CONFIG["port"],
    database=DB_CONFIG["database"]
)

engine = create_engine(
    database_url,
    pool_pre_ping=True,
    pool_size=max(1, settings.nexus_db_pool_size),
    max_overflow=max(0, settings.nexus_db_max_overflow),
    pool_timeout=max(1, settings.nexus_db_pool_timeout),
    pool_recycle=max(0, settings.nexus_db_pool_recycle),
)
