"""Environment-only configuration for the private background worker.

Deployment assumptions:
    * The worker runs on a private network and exposes no public ports.
    * Redis is reached through internal service DNS or a private VPC address.
    * The orchestrator injects REDIS_URL from a secret manager at runtime.
    * Source code, images, and tests contain no credentials or secret defaults.
"""

from typing import Literal

from pydantic import Field, RedisDsn, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class WorkerSettings(BaseSettings):
    """Worker settings sourced from environment variables only.

    REDIS_URL is required and must point at the private Redis endpoint.
    DATABASE_URL is required and must be an asyncpg PostgreSQL DSN. Neither
    value has a secret default. Non-secret operational defaults below may be
    overridden with WORKER_-prefixed variables.
    """

    model_config = SettingsConfigDict(
        env_file=None,
        env_prefix="WORKER_",
        case_sensitive=False,
        extra="ignore",
    )

    redis_url: RedisDsn = Field(
        ...,
        alias="REDIS_URL",
        description="Private Redis DSN injected by the deployment secret manager.",
    )
    database_url: str = Field(
        ...,
        alias="DATABASE_URL",
        min_length=1,
        description="Async PostgreSQL DSN (postgresql+asyncpg://) for the shared ledger.",
    )
    queue_name: str = Field(default="arq:queue", min_length=1)
    max_jobs: int = Field(default=16, ge=1)
    job_timeout_seconds: int = Field(default=300, ge=1)
    result_ttl_seconds: int = Field(default=3600, ge=1)
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR"] = Field(default="INFO")

    # Operational jobs (non-secret).
    low_credit_threshold_microcredits: int = Field(default=1_000_000, ge=0)
    reconciliation_batch_size: int = Field(default=500, ge=1, le=5000)
    reservation_expiry_batch_size: int = Field(default=500, ge=1, le=5000)
    low_credit_batch_size: int = Field(default=500, ge=1, le=5000)
    reconciliation_hour_utc: int = Field(default=2, ge=0, le=23)

    # Optional integrations. Blank means "disabled" so local defaults boot.
    resend_api_key: str = Field(default="", alias="RESEND_API_KEY")
    email_from: str = Field(default="", alias="EMAIL_FROM")
    email_from_name: str = Field(default="AI API Gateway", alias="EMAIL_FROM_NAME")
    alert_webhook_url: str = Field(default="", alias="ALERT_WEBHOOK_URL")

    @field_validator("database_url")
    @classmethod
    def _database_url_not_blank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("DATABASE_URL must not be blank")
        return value
