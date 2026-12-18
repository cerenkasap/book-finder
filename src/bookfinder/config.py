from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Config comes from env vars (12-factor). Never hardcode secrets or prices."""

    model_config = SettingsConfigDict(env_prefix="BOOKFINDER_", env_file=".env")

    data_path: Path = Path("data/sample_books.json")
    default_k: int = 5
    # Postgres URL (local Docker or Neon). Unset = in-memory reading log, lost on restart.
    database_url: str | None = None
    # Shared secret for write endpoints (X-API-Key header). Unset = open, for local dev only.
    api_key: str | None = None
    # Hardcover personal access token (scopes: read:me:content, read:library,
    # read:catalog:data). Unset = Hardcover sync disabled.
    hardcover_token: str | None = None
    # Sync automatically every N minutes while the server runs. Unset = manual only.
    hardcover_sync_minutes: int | None = None
    # Uptime Kuma "push" URL, pinged after each successful sync. If the pings stop
    # (expired token, crash), Kuma alerts you. Unset = no heartbeat.
    heartbeat_url: str | None = None


settings = Settings()
