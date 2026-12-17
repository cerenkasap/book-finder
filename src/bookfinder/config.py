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
    max_import_bytes: int = 5_000_000


settings = Settings()
