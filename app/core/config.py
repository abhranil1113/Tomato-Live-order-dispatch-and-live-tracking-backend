from functools import lru_cache

from pydantic import model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    app_name: str = "Tomato Live API"
    app_env: str = "development"
    debug: bool = False
    api_v1_prefix: str = "/api"
    secret_key: str = "change-me-before-production-change-me"
    access_token_expire_minutes: int = 60
    tracking_token_expire_minutes: int = 5
    cors_origins: str = "http://localhost:3000,http://localhost:5173"

    database_url: str = "postgresql+psycopg://postgres:postgres@localhost:5432/tomato_live"
    db_pool_size: int = 5
    db_max_overflow: int = 2
    db_pool_timeout: int = 30
    db_pool_recycle: int = 1800
    redis_url: str = "redis://localhost:6379/0"
    redis_key_prefix: str = "tomato_live"

    enable_eval_endpoints: bool = False
    webhook_secret: str = "whsec_aiopen_r2_test"
    webhook_tolerance_seconds: int = 300

    razorpay_key_id: str | None = None
    razorpay_key_secret: str | None = None
    razorpay_webhook_secret: str | None = None
    razorpay_base_url: str = "https://api.razorpay.com/v1"
    openai_api_key: str | None = None
    openai_model: str = "gpt-4.1-mini"

    dispatch_radius_km: float = 8.0
    offer_ttl_seconds: int = 30
    rider_offline_seconds: int = 60
    location_db_persist_seconds: int = 30
    batch_radius_km: float = 1.5
    base_delivery_fee_paise: int = 3000
    max_surge_multiplier: float = 1.5

    worker_poll_seconds: float = 1.0
    worker_batch_size: int = 100

    notification_reminder_minutes: str = "3,5,7,10"
    notification_retention_days: int = 30
    notification_max_retries: int = 3
    notification_retry_backoff_seconds: int = 30
    scheduled_job_poll_seconds: float = 5.0
    scheduled_job_batch_size: int = 50
    scheduled_job_stale_lock_seconds: int = 300
    notification_cleanup_interval_seconds: int = 3600
    sse_heartbeat_seconds: int = 15

    @property
    def reminder_minute_offsets(self) -> list[int]:
        values = []
        for part in self.notification_reminder_minutes.split(","):
            part = part.strip()
            if part.isdigit() and int(part) > 0:
                values.append(int(part))
        return values or [3, 5, 7, 10]

    @property
    def cors_origin_list(self) -> list[str]:
        return [origin.strip() for origin in self.cors_origins.split(",") if origin.strip()]

    @model_validator(mode="after")
    def validate_pool_settings(self):
        if self.db_pool_size <= 0:
            raise ValueError("DB_POOL_SIZE must be positive")
        if self.db_max_overflow < 0:
            raise ValueError("DB_MAX_OVERFLOW must be non-negative")
        if self.db_pool_timeout <= 0:
            raise ValueError("DB_POOL_TIMEOUT must be positive")
        if self.db_pool_recycle <= 0:
            raise ValueError("DB_POOL_RECYCLE must be positive")
        return self

    @model_validator(mode="after")
    def validate_production_secrets(self):
        if self.is_production and (len(self.secret_key) < 32 or self.secret_key.lower().startswith(("change-me", "replace-this"))):
            raise ValueError("SECRET_KEY must be a strong random value of at least 32 characters in production")
        return self

    @property
    def is_production(self) -> bool:
        return self.app_env.lower() == "production"


@lru_cache
def get_settings() -> Settings:
    return Settings()


settings = get_settings()
