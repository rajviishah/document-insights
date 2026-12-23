from functools import lru_cache

from pydantic import Field, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    app_env: str = "local"
    log_level: str = "INFO"
    log_json: bool = True

    mongo_uri: str = "mongodb://localhost:27017"
    mongo_db: str = "document_insights"
    mongo_timeout_ms: int = Field(3000, gt=0)

    redis_url: str = "redis://localhost:6379/0"
    redis_timeout_seconds: float = Field(0.5, gt=0)

    max_active_jobs_per_user: int = Field(3, ge=1)
    rate_limit_key_ttl_seconds: int = Field(3600, gt=0)
    cache_ttl_seconds: int = Field(24 * 3600, gt=0)
    processing_lock_ttl_seconds: int = Field(120, gt=0)

    max_upload_bytes: int = Field(5 * 1024 * 1024, gt=0)
    max_content_chars: int = Field(100_000, gt=0)

    worker_concurrency: int = Field(5, ge=1)
    worker_poll_interval_seconds: float = Field(1.0, gt=0)
    worker_min_delay_seconds: float = Field(10.0, ge=0)
    worker_max_delay_seconds: float = Field(30.0, ge=0)
    worker_failure_rate: float = Field(0.1, ge=0, le=1)
    worker_max_attempts: int = Field(3, ge=1)
    worker_retry_base_seconds: float = Field(5.0, ge=0)
    worker_retry_max_seconds: float = Field(300.0, ge=0)
    worker_duplicate_wait_seconds: float = Field(3.0, ge=0)
    worker_stale_after_seconds: int = Field(120, gt=0)
    worker_reaper_interval_seconds: float = Field(30.0, gt=0)
    worker_shutdown_grace_seconds: float = Field(35.0, ge=0)

    @model_validator(mode="after")
    def _check_ranges(self) -> "Settings":
        if self.worker_min_delay_seconds > self.worker_max_delay_seconds:
            raise ValueError("WORKER_MIN_DELAY_SECONDS must be <= WORKER_MAX_DELAY_SECONDS")
        # A job that outlives its stale timeout would be handed to a second worker.
        if self.worker_stale_after_seconds <= self.worker_max_delay_seconds:
            raise ValueError("WORKER_STALE_AFTER_SECONDS must exceed WORKER_MAX_DELAY_SECONDS")
        return self


@lru_cache
def get_settings() -> Settings:
    return Settings()
