"""Everything the app holds while it runs, built once at startup.

One typed object instead of loose attributes on ``app.state``, so the type checker
knows what each route gets and tests can swap a single piece.
"""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass, field
from datetime import datetime, timedelta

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
from bookfinder.storage.job_queue import InMemoryJobQueue, JobQueue, PostgresJobQueue
from bookfinder.storage.picks import InMemoryPickStore, PickStore, PostgresPickStore
from bookfinder.storage.reading_log import (
    InMemoryReadingLog,
    OnNewBook,
    PostgresReadingLog,
    ReadingLog,
)
from bookfinder.storage.suggestions import (
    InMemorySuggestionStore,
    PostgresSuggestionStore,
    RateLimiter,
    SuggestionStore,
)

logger = logging.getLogger("bookfinder")

RECOMMEND = "recommend"  # the job kind, and its dedupe key: one waiting run is enough
# Lets a sync finish storing its other new books before the agent reads the log.
SETTLE = timedelta(minutes=2)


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
    jobs: JobQueue
    feedback: FeedbackStore  # my 👍/👎 on the picks
    anthropic: anthropic.Anthropic | None  # None: the recommender is off
    hardcover: HardcoverClient | None  # None: sync and catalog search are off
    sync_status: SyncStatus
    suggest_limiter: RateLimiter = field(default_factory=lambda: RateLimiter(limit=5, window=3600))


def ask_for_picks_on_new_book(jobs: JobQueue) -> OnNewBook | None:
    """New picks only after a newly logged book, so a quiet month costs nothing."""
    days = settings.recommend_min_days
    if days is None:
        return None
    return lambda conn: jobs.enqueue(
        RECOMMEND, dedupe_key=RECOMMEND, delay=SETTLE, min_gap=timedelta(days=days), conn=conn
    )


def make_reading_log(on_new_book: OnNewBook | None) -> ReadingLog:
    if settings.database_url:
        log = PostgresReadingLog(settings.database_url, on_new_book)
        log.init_schema()
        return log
    logger.warning("BOOKFINDER_DATABASE_URL not set: reading log is in memory only")
    return InMemoryReadingLog(on_new_book)


def build_services() -> Services:
    """Postgres when a database URL is set, in-memory stores otherwise (tests, local)."""
    db = settings.database_url
    hardcover = HardcoverClient(settings.hardcover_token) if settings.hardcover_token else None
    auto = settings.hardcover_sync_minutes if hardcover else None
    jobs = PostgresJobQueue(db) if db else InMemoryJobQueue()
    return Services(
        index=SearchIndex(load_books(settings.data_path)),
        reading_log=make_reading_log(ask_for_picks_on_new_book(jobs)),
        jobs=jobs,
        suggestions=PostgresSuggestionStore(db) if db else InMemorySuggestionStore(),
        picks=PostgresPickStore(db) if db else InMemoryPickStore(),
        feedback=PostgresFeedbackStore(db) if db else InMemoryFeedbackStore(),
        # The SDK reads ANTHROPIC_API_KEY itself; without it the recommender stays off.
        anthropic=anthropic.Anthropic() if os.environ.get("ANTHROPIC_API_KEY") else None,
        hardcover=hardcover,
        sync_status=SyncStatus(enabled=hardcover is not None, auto_minutes=auto),
    )
