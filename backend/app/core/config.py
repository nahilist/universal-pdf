from typing import Any, Optional

from pydantic import field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )

    app_name: str = "LinguaFlow API"
    app_version: str = "0.1.0"
    debug: bool = False

    @field_validator("debug", mode="before")
    @classmethod
    def parse_debug(cls, v: Any) -> bool:
        if isinstance(v, bool):
            return v
        if isinstance(v, str):
            return v.lower() in ("true", "1", "yes", "on")
        return bool(v)

    database_url: str = (
        "postgresql+asyncpg://linguaflow:linguaflow@postgres:5432/linguaflow"
    )
    redis_url: str = "redis://redis:6379/0"

    secret_key: str = "change-me-in-production"
    algorithm: str = "HS256"
    access_token_expire_minutes: int = 30

    max_upload_size: int = 50 * 1024 * 1024
    max_pages: int = 200

    translation_provider: str = "google"
    translation_chunk_chars: int = 3500
    translation_workers: int = 4
    translation_request_timeout_seconds: float = 20.0
    translation_max_retries: int = 4
    translation_retry_base_seconds: float = 0.75

    job_storage_dir: str = "data/jobs"
    job_retention_count: int = 200

    clerk_pem_public_key: Optional[str] = None
    clerk_jwks_url: Optional[str] = None
    clerk_issuer: Optional[str] = None


settings = Settings()
