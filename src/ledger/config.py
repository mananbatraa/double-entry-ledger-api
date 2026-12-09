"""Runtime configuration, read from environment variables (prefix ``LEDGER_``)."""

from __future__ import annotations

from functools import lru_cache

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="LEDGER_", env_file=".env", extra="ignore")

    database_url: str = Field(
        default="postgresql+psycopg://postgres:postgres@localhost:5432/ledger",
        description="SQLAlchemy URL of the Postgres database.",
    )
    db_pool_size: int = Field(default=10, ge=1)
    db_max_overflow: int = Field(default=10, ge=0)
    #: How many times a transaction that hit a serialization failure or deadlock is retried.
    tx_max_retries: int = Field(default=5, ge=0)
    #: Idempotency records older than this are eligible for cleanup.
    idempotency_ttl_hours: int = Field(default=24, ge=1)
    #: Largest page a list endpoint returns.
    max_page_size: int = Field(default=200, ge=1)
    log_level: str = "INFO"


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()
