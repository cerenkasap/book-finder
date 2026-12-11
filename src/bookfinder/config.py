from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Config comes from env vars (12-factor). Never hardcode secrets or prices."""

    model_config = SettingsConfigDict(env_prefix="BOOKFINDER_", env_file=".env")

    data_path: Path = Path("data/sample_books.json")
    default_k: int = 5


settings = Settings()
