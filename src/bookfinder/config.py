from pathlib import Path
from typing import Literal

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


def _default_prompts_dir() -> Path:
    """The repo's prompts/ when running from a checkout, else ./prompts (the Docker image)."""
    repo = Path(__file__).resolve().parents[2] / "prompts"
    return repo if repo.is_dir() else Path("prompts")


class Settings(BaseSettings):
    """Config comes from env vars (12-factor). Never hardcode secrets or prices."""

    model_config = SettingsConfigDict(env_prefix="BOOKFINDER_", env_file=".env")

    data_path: Path = Path("data/sample_books.json")
    prompts_dir: Path = Field(default_factory=_default_prompts_dir)
    default_k: int = 5
    # Postgres URL (local Docker or Neon). Unset = in-memory reading log, lost on restart.
    database_url: str | None = None
    # Shared secret for write endpoints (X-API-Key header). Unset = open, for local dev only.
    api_key: str | None = None
    # Hardcover personal access token (scopes: read:me:content, read:library,
    # read:catalog:data, read:catalog:search). Unset = Hardcover sync disabled.
    hardcover_token: str | None = None
    # Sync automatically every N minutes while the server runs. Unset = manual only.
    hardcover_sync_minutes: int | None = None
    # Uptime Kuma "push" URL, pinged after each successful sync. If the pings stop
    # (expired token, crash), Kuma alerts you. Unset = no heartbeat.
    heartbeat_url: str | None = None

    # Public shelf (/shelf): a read-only page of your finished books to share.
    public_shelf: bool = True
    owner_name: str = "My"  # header reads "<owner_name>'s library"
    public_ratings: bool = False  # off: the shelf shows only title and author
    # ntfy topic for phone pushes (new book suggestions). Unset = no pushes.
    ntfy_topic: str | None = None
    ntfy_server: str = "https://ntfy.sh"

    # Recommender agent (Claude). Runs only when ANTHROPIC_API_KEY is set in the env.
    recommender_model: str = "claude-sonnet-5-6"
    recommender_effort: Literal["low", "medium", "high", "xhigh", "max"] = (
        "medium"  # low | medium | high: more effort = more tool calls
    )
    # File name in prompts/, without .txt. The eval compares versions; this picks the live one.
    recommender_prompt: str = "recommender_v4"
    recommendations: int = 5  # picks per run
    # Give up on one Claude request after this long, and try it once more. A normal one takes
    # about 4 s. The SDK's own limits (10 minutes, two more tries) would hide an outage.
    recommender_timeout_seconds: float = 90
    # $ per million tokens, only to show what a run cost. Unset = cost not shown.
    recommender_price_in: float | None = None
    recommender_price_out: float | None = None
    # Prompt caching has its own prices: reading repeats is cheaper, storing new text dearer.
    recommender_price_cache_read: float | None = None
    recommender_price_cache_write: float | None = None
    # Services. True on the web app when a separate recommender service takes the jobs.
    recommender_service: bool = False
    # True on the web app when a separate notification service sends the pushes.
    notifier_service: bool = False
    # Shared by the web app and the recommender, for /internal. Unset = /internal is closed.
    service_key: str | None = None
    # Password for the `bookfinder_jobs` login, which can use the jobs table and nothing else.
    # The web app creates the login at startup. Unset = no such login.
    jobs_db_password: str | None = None
    # Where the recommender service finds the web app.
    web_url: str = "http://localhost:8000"
    # Where traces go, e.g. http://jaeger:4318/v1/traces. Unset = no tracing.
    otlp_endpoint: str | None = None
    # Run after you log a new book, at most once per this many days (batches a busy week).
    # Unset = only when you press the button. No new books = no run = no cost.
    recommend_min_days: int | None = 1

    @field_validator("recommender_service", mode="before")
    @classmethod
    def _empty_is_off(cls, value: object) -> object:
        """docker-compose.yml passes an empty string when there is no Claude key."""
        return value or False


settings = Settings()
