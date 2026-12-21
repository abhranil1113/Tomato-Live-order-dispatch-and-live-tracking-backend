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

    @property
    def cors_origin_list(self) -> list[str]:
        return [origin.strip() for origin in self.cors_origins.split(",") if origin.strip()]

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
