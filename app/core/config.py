import os
from functools import lru_cache

from pydantic import Field, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    app_env: str = "development"
    app_name: str = "AI E-Learning Platform"
    api_prefix: str = "/api"
    secret_key: str = "change-me-in-development"
    access_token_expire_seconds: int = 900
    refresh_token_expire_days: int = 7
    app_timezone: str = "Asia/Ho_Chi_Minh"

    database_url: str = "postgresql+asyncpg://postgres:postgres@localhost:5432/elearning"
    database_url_sync: str = "postgresql+psycopg2://postgres:postgres@localhost:5432/elearning"
    test_database_url: str = ""
    test_database_url_sync: str = ""

    aws_region: str = "ap-southeast-1"
    storage_endpoint_url: str = ""
    storage_access_key: str = ""
    storage_secret_key: str = ""
    s3_bucket_name: str = "elearning-media"
    s3_public_base_url: str = ""
    cloudfront_domain: str = ""
    cors_origins: list[str] = Field(default_factory=lambda: ["http://localhost:3000"])

    upload_max_total_bytes: int = 5 * 1024 * 1024 * 1024
    upload_recommended_part_bytes: int = 52428800
    upload_max_part_bytes: int = 200 * 1024 * 1024
    upload_min_part_bytes: int = 5 * 1024 * 1024
    upload_presigned_url_expire_seconds: int = 3600

    openai_api_key: str = ""
    gemini_api_key: str = ""
    gemini_api_keys: list[str] = Field(default_factory=list)
    gemini_api_key_1: str = ""
    gemini_api_key_2: str = ""
    gemini_api_key_3: str = ""
    ai_primary_model: str = "gemini-3.5-flash-lite"
    ai_fallback_model: str = "gemini-3.5-flash"
    embedding_provider: str = "gemini"
    embedding_model: str = "gemini-embedding-2"
    embedding_dim: int = 1536

    whisper_model_size: str = "small"
    whisper_device: str = "auto"
    whisper_compute_type: str = "int8"
    whisper_beam_size: int = 5
    whisper_vad_filter: bool = True
    whisper_language: str = "vi"

    payos_client_id: str = ""
    payos_api_key: str = ""
    payos_checksum_key: str = ""
    payos_return_url: str = "http://localhost:8000/api/orders/payos-return"
    payos_cancel_url: str = "http://localhost:8000/api/orders/payos-cancel"
    order_ttl_seconds: int = 900

    smtp_host: str = ""
    smtp_port: int = 587
    smtp_user: str = ""
    smtp_password: str = ""
    emails_from_email: str = ""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )

    @model_validator(mode="after")
    def validate_settings(self) -> "Settings":
        if self.app_env in {"staging", "production"} and self.secret_key == "change-me-in-development":
            raise ValueError("SECRET_KEY must be changed outside development")
        if self.embedding_dim <= 0:
            raise ValueError("EMBEDDING_DIM must be greater than zero")
        return self

    @property
    def resolved_gemini_api_keys(self) -> list[str]:
        """Collect all configured Gemini API keys in deterministic order without duplicates."""
        candidates: list[str] = [
            *self.gemini_api_keys,
            self.gemini_api_key,
            self.gemini_api_key_1,
            self.gemini_api_key_2,
            self.gemini_api_key_3,
        ]
        # Also pick up any additional GEMINI_API_KEY_<N> environment variables if defined.
        numbered_envs = sorted(
            (int(k.removeprefix("GEMINI_API_KEY_")), v)
            for k, v in os.environ.items()
            if k.startswith("GEMINI_API_KEY_") and k.removeprefix("GEMINI_API_KEY_").isdigit()
        )
        candidates.extend(val for _, val in numbered_envs)

        deduped: list[str] = []
        seen: set[str] = set()
        for raw in candidates:
            key = raw.strip()
            if key and key not in seen:
                deduped.append(key)
                seen.add(key)
        return deduped

    @property
    def embedding_max_input_tokens(self) -> int:
        """Return max input token limit for the configured embedding model."""
        model = self.embedding_model.lower()
        if "gemini-embedding-001" in model:
            return 2048
        if "gemini-embedding-2" in model:
            return 8192
        if "text-embedding-3-" in model:
            return 8191
        return 2048


@lru_cache
def get_settings() -> Settings:
    return Settings()


settings = get_settings()
