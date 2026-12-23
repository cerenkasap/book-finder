"""Everything the app holds while it runs, built once at startup.

One typed object instead of loose attributes on ``app.state``, so the type checker
knows what each route gets and tests can swap a single piece.
"""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass, field
from datetime import datetime

import anthropic
from pydantic import BaseModel

from bookfinder.config import settings
from bookfinder.integrations.hardcover import HardcoverClient, SyncResult
from bookfinder.search import SearchIndex, load_books
from bookfinder.storage.feedback import (
    FeedbackStore,
    InMemoryFeedbackStore,
    PostgresFeedbackStore,
)
from bookfinder.storage.picks import InMemoryPickStore, PickStore, PostgresPickStore
from bookfinder.storage.reading_log import InMemoryReadingLog, PostgresReadingLog, ReadingLog
from bookfinder.storage.suggestions import (
    InMemorySuggestionStore,
    PostgresSuggestionStore,
    RateLimiter,
    SuggestionStore,
)

logger = logging.getLogger("bookfinder")


class SyncStatus(BaseModel):
    """What the page shows next to the Sync button. Kept in memory: resets on restart."""

    enabled: bool
    auto_minutes: int | None
    last_run_at: datetime | None = None
    last_result: SyncResult | None = None
    last_error: str | None = None


@dataclass
class Services:
    index: SearchIndex
    reading_log: ReadingLog
    suggestions: SuggestionStore
    picks: PickStore
    feedback: FeedbackStore  # my 👍/👎 on the picks
    anthropic: anthropic.Anthropic | None  # None: the recommender is off
    hardcover: HardcoverClient | None  # None: sync and catalog search are off
    sync_status: SyncStatus
    suggest_limiter: RateLimiter = field(default_factory=lambda: RateLimiter(limit=5, window=3600))


def make_reading_log() -> ReadingLog:
    if settings.database_url:
        log = PostgresReadingLog(settings.database_url)
        log.init_schema()
        return log
    logger.warning("BOOKFINDER_DATABASE_URL not set: reading log is in memory only")
    return InMemoryReadingLog()


def build_services() -> Services:
    """Postgres when a database URL is set, in-memory stores otherwise (tests, local)."""
    db = settings.database_url
    hardcover = HardcoverClient(settings.hardcover_token) if settings.hardcover_token else None
    auto = settings.hardcover_sync_minutes if hardcover else None
    return Services(
        index=SearchIndex(load_books(settings.data_path)),
        reading_log=make_reading_log(),
        suggestions=PostgresSuggestionStore(db) if db else InMemorySuggestionStore(),
        picks=PostgresPickStore(db) if db else InMemoryPickStore(),
        feedback=PostgresFeedbackStore(db) if db else InMemoryFeedbackStore(),
        # The SDK reads ANTHROPIC_API_KEY itself; without it the recommender stays off.
        anthropic=anthropic.Anthropic() if os.environ.get("ANTHROPIC_API_KEY") else None,
        hardcover=hardcover,
        sync_status=SyncStatus(enabled=hardcover is not None, auto_minutes=auto),
    )
