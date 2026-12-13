"""Application configuration, loaded from environment variables (never hard-coded)."""

from functools import lru_cache

from pydantic import AliasChoices, Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    # --- Infrastructure -------------------------------------------------
    database_url: str = "postgresql+psycopg://research:research@localhost:5432/research"
    redis_url: str = "redis://localhost:6379/0"

    @field_validator("database_url")
    @classmethod
    def _psycopg_driver(cls, v: str) -> str:
        # Hosted Postgres (Railway, Heroku, ...) hands out postgres:// or
        # postgresql:// URLs; SQLAlchemy needs the psycopg 3 driver named.
        for prefix in ("postgres://", "postgresql://"):
            if v.startswith(prefix):
                return "postgresql+psycopg://" + v[len(prefix):]
        return v

    # --- API / dashboard ------------------------------------------------
    # Optional bearer token. When set, every API request must send
    # "Authorization: Bearer <token>". The dashboard proxy adds it server-side.
    api_auth_token: str | None = None
    cors_origins: list[str] = Field(default_factory=lambda: ["http://localhost:3000"])
    default_user_email: str = "owner@localhost"
    default_user_name: str = "Owner"

    # --- Claude ---------------------------------------------------------
    # The SDK also reads ANTHROPIC_API_KEY on its own; it is listed here so
    # the status endpoint can report whether it is configured.
    # RESEARCH_ANTHROPIC_API_KEY is accepted too, for hosts that reserve or
    # strip ANTHROPIC_API_KEY (e.g. some managed agent sandboxes).
    anthropic_api_key: str | None = Field(
        default=None, validation_alias=AliasChoices("ANTHROPIC_API_KEY", "RESEARCH_ANTHROPIC_API_KEY")
    )
    claude_model: str = "claude-opus-5-5"
    # low | medium | high | xhigh | max
    claude_effort: str = "medium"
    # Server-side refusal fallback (beta). Disable for platforms without it.
    claude_server_fallbacks: bool = True

    # --- YouTube Data API v3 -------------------------------------------
    youtube_api_key: str | None = None
    youtube_daily_quota_units: int = 10_000
    youtube_region_code: str | None = None
    youtube_relevance_language: str | None = None
    # none | youtube_transcript_api (unofficial, see docs/DEVICEFARM.md)
    transcript_provider: str = "none"

    # --- NexLev (optional video source; no YouTube quota) ----------------
    # NexLev API key (dashboard -> Nexlev API -> Create API Key; needs NexLev Pro).
    nexlev_api_key: str | None = None
    nexlev_api_url: str = "https://prod.dashboard.nexlev.io"

    # --- DeviceFarm.io device (ADB, from the Automation add-on) ---------
    # host:port shown in the DeviceFarm dashboard after enabling ADB.
    device_adb_address: str | None = None
    device_name: str = "DeviceFarm Android phone"
    adb_path: str = "adb"
    # Optional one-line command DeviceFarm shows to authorise the ADB session.
    # It is split with shlex and run (no shell) after `adb connect`.
    device_adb_login_command: str | None = None
    # Android package used for playback. Empty string -> let Android choose.
    device_youtube_package: str = "com.google.android.youtube"
    device_command_timeout_s: int = 30

    # --- DeviceFarm.io automatic power (optional) -----------------------
    # When both are set, each research run starts the phone, enables ADB,
    # reads its address (DEVICE_ADB_ADDRESS is then not needed) and stops the
    # phone afterwards, so per-minute billing only covers the run.
    devicefarm_api_key: str | None = None
    devicefarm_phone_id: str | None = None
    devicefarm_api_url: str = "https://devicefarm.io"
    # DeviceFarm stops the phone at this deadline even if the worker dies.
    # A run that needs longer loses the phone and finishes without it.
    devicefarm_max_minutes: int = 30
    # "https": drive the phone through DeviceFarm's HTTPS API (reliable).
    # "adb": ADB first, HTTPS fallback. On DeviceFarm phones ADB has proved
    # unreliable (refused connections, empty screen reads and screenshots).
    devicefarm_transport: str = "https"
    # Research runs at the same time, each on its own phone. 1 = one run at a
    # time (any free phone, or the campaign's chosen phone). Also sets the
    # worker's concurrency (max 20). More runs use phone minutes that much faster.
    max_parallel_runs: int = 1
    # DeviceFarm catalog app id of the YouTube app: installed automatically on
    # a phone that doesn't have it (e.g. a newly added phone). Empty = never.
    devicefarm_youtube_app_id: str | None = None

    # --- Posting approved comments (optional) ---------------------------
    # Google Cloud OAuth client (type "Web application") with the YouTube Data
    # API v3 enabled. Authorised redirect URI:
    #   <PUBLIC_DASHBOARD_URL>/api/youtube/oauth/callback
    google_oauth_client_id: str | None = None
    google_oauth_client_secret: str | None = None
    public_dashboard_url: str = "http://localhost:3000"
    # >= 32 random characters; encrypts the stored refresh token. Keep it stable.
    token_encryption_key: str | None = None

    # --- Scheduler ------------------------------------------------------
    scheduler_tick_seconds: int = 60
    session_stale_after_minutes: int = 120


@lru_cache
def get_settings() -> Settings:
    return Settings()
