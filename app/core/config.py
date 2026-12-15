"""Application settings, loaded from environment variables (and `.env` in local dev).

Every secret and per-provider credential lives here; nothing is hard-coded elsewhere.
"""

from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import Field, SecretStr, computed_field, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

_DEV_JWT_SECRET = "dev-insecure-change-me-dev-insecure-change-me"  # noqa: S105 - local dev only


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    environment: Literal["local", "test", "staging", "production"] = "local"
    log_level: str = "INFO"

    # --- HTTP
    api_v1_prefix: str = "/api/v1"
    cors_origins: list[str] = Field(default_factory=lambda: ["http://localhost:5173"])

    # --- Database / queue
    database_url: str = "postgresql+asyncpg://atlas:atlas@localhost:5432/atlas"
    database_echo: bool = False
    redis_url: str = "redis://localhost:6379/0"

    # --- Auth
    # Used to sign JWTs and OAuth `state` values. MUST be overridden outside local dev.
    jwt_secret: SecretStr = SecretStr(_DEV_JWT_SECRET)
    jwt_algorithm: str = "HS256"
    jwt_issuer: str = "cycling-atlas"
    access_token_ttl_minutes: int = 60
    # Single-user now, public later: when False, only the very first account may register.
    registration_open: bool = False

    # Fernet key (urlsafe base64, 32 bytes) used to encrypt provider OAuth tokens at rest.
    # Generate with:
    #   python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
    token_encryption_key: SecretStr = SecretStr("")

    # --- Uploads
    upload_dir: Path = Path("./data/uploads")
    max_upload_bytes: int = 50 * 1024 * 1024

    # --- Strava
    strava_client_id: str = ""
    strava_client_secret: SecretStr = SecretStr("")
    # Where Strava sends the browser after consent. Normally a frontend route that then
    # POSTs `code` + `state` to /api/v1/integrations/strava/exchange.
    strava_redirect_uri: str = "http://localhost:5173/integrations/strava/callback"
    strava_scopes: str = "read,activity:read_all"
    strava_api_base: str = "https://www.strava.com/api/v3"
    strava_oauth_base: str = "https://www.strava.com/oauth"

    # --- Garmin (adapter is a stub; credentials reserved for when it is implemented)
    garmin_consumer_key: str = ""
    garmin_consumer_secret: SecretStr = SecretStr("")

    # --- Worker
    worker_max_jobs: int = 4
    worker_job_timeout_s: int = 300
    # Must exceed the longest retry deferral (Strava's 15-minute rate-limit window).
    stale_job_requeue_after_s: int = 1200

    @model_validator(mode="after")
    def _require_real_secrets_outside_dev(self) -> "Settings":
        if self.environment in ("staging", "production"):
            secret = self.jwt_secret.get_secret_value()
            if secret == _DEV_JWT_SECRET or len(secret) < 32:
                raise ValueError("JWT_SECRET must be set to a random value of 32+ chars")
        return self

    @computed_field  # type: ignore[prop-decorator]
    @property
    def strava_enabled(self) -> bool:
        return bool(self.strava_client_id and self.strava_client_secret.get_secret_value())


@lru_cache
def get_settings() -> Settings:
    return Settings()
