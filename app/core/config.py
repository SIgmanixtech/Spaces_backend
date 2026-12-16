"""Application settings loaded from environment variables and ``.env``."""

import os
from functools import lru_cache
from pathlib import Path
from typing import Annotated, Literal
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

from pydantic import AnyHttpUrl, SecretStr, ValidationError, field_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict
from sqlalchemy.engine import make_url

BACKEND_ROOT = Path(__file__).resolve().parents[2]
ENV_FILE = BACKEND_ROOT / ".env"

_ACCEPTED_DRIVERS = {"postgres", "postgresql", "postgresql+psycopg"}


class ConfigurationError(RuntimeError):
    """Raised at startup when required settings are missing or invalid."""


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file_encoding="utf-8",
        env_ignore_empty=True,
        extra="ignore",
        hide_input_in_errors=True,
    )

    app_env: Literal["development", "test", "production"] = "development"
    app_host: str = "127.0.0.1"
    app_port: int = 8000
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"] = "INFO"
    # "text" prints one readable line per request (default outside production);
    # "json" prints structured lines for log collectors (default in production).
    log_format: Literal["text", "json"] | None = None

    database_url: SecretStr

    supabase_url: AnyHttpUrl
    # Browser-safe key, used here only to call Supabase Auth's sign-in endpoints.
    supabase_publishable_key: SecretStr | None = None
    supabase_secret_key: SecretStr | None = None
    property_storage_bucket: str = "property-files"
    # Where uploaded files go: Supabase Storage, or a local folder for development
    # and tests only. "supabase" needs SUPABASE_SECRET_KEY and an existing private bucket.
    storage_backend: Literal["supabase", "local"] = "supabase"
    local_storage_dir: Path = BACKEND_ROOT / "var" / "uploads"
    max_upload_mb: int = 10
    # Most files one owner (a property itself, or one building, layout, space or asset) may hold.
    max_files_per_owner: int = 40

    supabase_jwt_audience: str = "authenticated"
    supabase_jwt_secret: SecretStr | None = None

    cors_allowed_origins: Annotated[list[str], NoDecode] = []
    # In production, addresses on a user's own computer (localhost) are dropped from the list
    # above unless this is true. Meant only for a staging server used while developing.
    cors_allow_localhost: bool = False
    # The API documentation pages. Unset: on everywhere except production.
    api_docs_enabled: bool | None = None
    # Limits on requests made without signing in (app/core/rate_limit.py).
    rate_limits_enabled: bool = True
    # The customer app's address. Links in Supabase emails (confirm sign-up, reset
    # password) send people back here; it must also be in Supabase's Redirect URLs.
    customer_app_url: AnyHttpUrl | None = None

    # Meta Ads lead import (Phase 3B-2, polling). Off until all three are set. The token
    # and secret are never logged or returned by the API. The Graph API version is taken
    # from Meta's documentation when the integration is set up (e.g. "v21.0").
    meta_graph_api_version: str | None = None
    meta_page_access_token: SecretStr | None = None
    # Used to sign each Graph API call (appsecret_proof).
    meta_app_secret: SecretStr | None = None
    meta_timeout_seconds: float = 10.0
    # Natural-language space search: Claude reads each search in context when
    # ANTHROPIC_API_KEY is set; without a key (or with this false) the built-in parser does.
    search_ai_enabled: bool = True
    anthropic_api_key: SecretStr | None = None
    search_ai_model: str = "claude-opus-5-5"
    search_ai_timeout_seconds: float = 10.0

    # Calendar dates (occupancy start/end, "today") are interpreted in this zone.
    # Timestamps are always stored and returned in UTC.
    business_timezone: str = "Asia/Kolkata"
    # Online payment with 10-minute checkout holds (12 Nov 2026). Off until a payment
    # gateway is chosen and approved: without one a hold could never be paid.
    online_payments_enabled: bool = False

    # Signs the short-lived QR access codes (16 Dec 2026). At least 32 characters. Without
    # it, production offers no QR access; elsewhere a random key per process is used, so
    # codes stop working when the server restarts. Never logged or returned.
    access_signing_key: SecretStr | None = None

    # Make monthly invoice DRAFTS for active contracts automatically: when the app starts,
    # then every few hours (1 Dec 2026). Off unless set, so no environment starts by
    # surprise. Admins can always make them from Accounts > Invoices. Never issues one.
    monthly_invoice_drafts_enabled: bool = False

    # Email through Resend (owner request of 5 Dec 2026): an admin emails an issued invoice
    # to its tenant, with the PDF (14 Dec 2026: never automatically when issued). The key
    # is never logged or returned. EMAIL_REDIRECT_TO sends every email to that one address
    # instead of the real recipient (for staging, so real tenants are never written to).
    resend_api_key: SecretStr | None = None
    email_from: str = "SIGMANIX SPACES <billing@sigmanixspaces.com>"
    email_redirect_to: str | None = None

    @field_validator("business_timezone")
    @classmethod
    def _check_timezone(cls, value: str) -> str:
        try:
            ZoneInfo(value)
        except Exception:
            raise ValueError("is not a valid IANA time zone name") from None
        return value

    @field_validator("log_level", mode="before")
    @classmethod
    def _upper_log_level(cls, value: object) -> object:
        return value.upper() if isinstance(value, str) else value

    @field_validator("database_url")
    @classmethod
    def _check_database_url(cls, value: SecretStr) -> SecretStr:
        # Messages here must never echo the value: it contains the password.
        try:
            url = make_url(value.get_secret_value())
        except Exception:
            raise ValueError("is not a valid PostgreSQL connection URL") from None
        if url.drivername not in _ACCEPTED_DRIVERS:
            raise ValueError(
                "must use postgresql:// or postgresql+psycopg:// (psycopg 3 is the only driver)"
            )
        if not url.host or not url.database:
            raise ValueError("must include a host and a database name")
        return value

    @field_validator("cors_allowed_origins", mode="before")
    @classmethod
    def _split_origins(cls, value: object) -> object:
        if isinstance(value, str):
            return [item.strip().rstrip("/") for item in value.split(",") if item.strip()]
        return value

    @field_validator("cors_allowed_origins")
    @classmethod
    def _check_origins(cls, value: list[str]) -> list[str]:
        for origin in value:
            if "*" in origin:
                raise ValueError(
                    "wildcard origins are not allowed; list each frontend origin explicitly"
                )
            if not origin.startswith(("http://", "https://")):
                raise ValueError("each origin must start with http:// or https://")
        return value

    @property
    def allowed_origins(self) -> list[str]:
        if not self.is_production or self.cors_allow_localhost:
            return self.cors_allowed_origins
        local = {"localhost", "127.0.0.1", "::1"}
        return [o for o in self.cors_allowed_origins if urlsplit(o).hostname not in local]

    @property
    def show_api_docs(self) -> bool:
        if self.api_docs_enabled is None:
            return not self.is_production
        return self.api_docs_enabled

    @property
    def is_production(self) -> bool:
        return self.app_env == "production"


def load_settings(env_file: Path | None = ENV_FILE) -> Settings:
    try:
        return Settings(_env_file=env_file)
    except ValidationError as exc:
        problems = [
            f"{'.'.join(str(part) for part in error['loc']).upper()}: {error['msg']}"
            for error in exc.errors(include_input=False, include_url=False)
        ]
        raise ConfigurationError(
            "Invalid backend configuration. Fix these settings in the environment or .env "
            "(see .env.example):\n  - " + "\n  - ".join(problems)
        ) from None


@lru_cache
def get_settings() -> Settings:
    # Tests configure everything through environment variables so a developer's
    # real .env (and the database it points to) is never picked up.
    testing = os.environ.get("APP_ENV", "").lower() == "test"
    return load_settings(None if testing else ENV_FILE)
