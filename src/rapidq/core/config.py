from functools import lru_cache
from typing import Literal

from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    # Real env vars win over .env.local, which wins over .env
    model_config = SettingsConfigDict(env_file=(".env", ".env.local"), extra="ignore")

    app_name: str = "rapidq"
    environment: Literal["development", "staging", "production"] = "development"
    debug: bool = False

    database_url: str = Field(repr=False)
    migration_database_url: str | None = Field(default=None, repr=False)

    # Optional so the worker Lambda runs without it; the API refuses to start when it's missing
    jwt_secret_key: SecretStr | None = Field(default=None, min_length=32)
    access_token_expire_minutes: int = Field(default=60, gt=0)

    brevo_api_key: SecretStr | None = None
    brevo_sender_email: str | None = None
    brevo_sender_name: str = "rapidq"

    aws_region: str = "eu-north-1"
    # Which worker type a worker Lambda serves; each worker function sets its own
    worker_type: str = "data"
    # Local dev only; on Lambda credentials come from the function's IAM role
    aws_profile: str | None = None
    # e.g. https://sqs.eu-north-1.amazonaws.com/123456789012/rapidq-
    sqs_queue_url_prefix: str | None = None
    # Holds job input and output files under {project_id}/
    s3_bucket_name: str | None = None
    # Browser origins allowed to call the API, e.g. ["http://localhost:3000"]
    cors_origins: list[str] = []

    # Unset means Sentry stays off
    sentry_dsn: SecretStr | None = None

    @field_validator("database_url", "migration_database_url")
    @classmethod
    def use_psycopg_driver(cls, url: str | None) -> str | None:
        if not url:
            return None
        for prefix in ("postgresql://", "postgres://"):
            if url.startswith(prefix):
                return "postgresql+psycopg://" + url.removeprefix(prefix)
        return url


@lru_cache
def get_settings() -> Settings:
    return Settings()  # type: ignore[call-arg]


def require_jwt_secret() -> str:
    secret = get_settings().jwt_secret_key
    if secret is None:
        raise RuntimeError("JWT_SECRET_KEY is not configured")
    return secret.get_secret_value()
