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
    #: Serve Prometheus metrics at /metrics and count requests.
    metrics_enabled: bool = True
    #: Require an API key (``Authorization: Bearer ...``) on every /v1 route. Turning it
    #: off makes every request an all-scopes anonymous caller: local experiments only.
    auth_enabled: bool = True
    #: last_used_at on an API key is refreshed at most this often (one UPDATE per key per
    #: interval instead of one per request).
    api_key_touch_interval_seconds: int = Field(default=60, ge=1)

    # Holds ----------------------------------------------------------------------------
    #: How long a hold reserves funds when the request does not say, and the most it may
    #: ask for (card networks let authorizations live 7 to 30 days).
    hold_default_ttl_seconds: int = Field(default=7 * 86_400, ge=1)
    hold_max_ttl_seconds: int = Field(default=30 * 86_400, ge=1)

    # Webhooks ---------------------------------------------------------------------
    #: Allow plain-http endpoint URLs (local development and tests only).
    webhook_allow_http: bool = False
    #: Attempts per delivery before it is marked dead.
    webhook_max_attempts: int = Field(default=8, ge=1, le=50)
    #: Backoff before attempt n+1 is about base * 2**(n-1) seconds (jittered), capped.
    webhook_backoff_base_seconds: float = Field(default=5.0, gt=0)
    webhook_backoff_max_seconds: float = Field(default=3600.0, gt=0)
    #: HTTP timeout for one delivery attempt.
    webhook_timeout_seconds: float = Field(default=10.0, gt=0)
    #: A claimed delivery is invisible to other workers this long; if the worker dies
    #: mid-send, the delivery becomes due again afterwards (at-least-once).
    webhook_lease_seconds: float = Field(default=60.0, gt=0)
    #: Deliveries claimed per worker poll, and sent concurrently.
    webhook_batch_size: int = Field(default=50, ge=1, le=500)
    #: Fairness: at most this many deliveries per endpoint in one claimed batch, so one
    #: endpoint's backlog (or retry storm) cannot fill a whole batch.
    webhook_max_per_endpoint: int = Field(default=10, ge=1, le=500)
    #: Circuit breaker: after this many consecutive failed attempts an endpoint's
    #: deliveries are held (no attempts spent) until a cooldown passes, then a single
    #: probe decides whether to close the circuit. 0 turns the breaker off.
    webhook_circuit_failure_threshold: int = Field(default=5, ge=0)
    #: Cooldown after the circuit opens; doubles after each failed probe, capped.
    webhook_circuit_cooldown_seconds: float = Field(default=30.0, gt=0)
    webhook_circuit_cooldown_max_seconds: float = Field(default=900.0, gt=0)
    #: Sleep between polls when the queue is empty.
    webhook_poll_interval_seconds: float = Field(default=1.0, gt=0)
    #: How long the previous secret keeps signing after a rotation.
    webhook_secret_grace_hours: int = Field(default=24, ge=0)
    #: Port of the worker's own Prometheus endpoint (0 turns it off).
    webhook_worker_metrics_port: int = Field(default=9101, ge=0, le=65535)

    # Reconciliation -----------------------------------------------------------------
    #: Largest statement upload accepted, in bytes and in lines.
    reconciliation_max_bytes: int = Field(default=10 * 1024 * 1024, ge=1024)
    reconciliation_max_lines: int = Field(default=50_000, ge=1)
    #: Default tolerance between a statement date and the ledger's effective date.
    reconciliation_window_days: int = Field(default=3, ge=0, le=31)


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()
