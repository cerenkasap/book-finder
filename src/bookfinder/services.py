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

from bookfinder.agent.recommender import make_client
from bookfinder.config import settings
from bookfinder.integrations.hardcover import HardcoverClient, SyncResult
from bookfinder.search import SearchIndex, load_books
from bookfinder.storage.feedback import (
    FeedbackStore,
    InMemoryFeedbackStore,
    PostgresFeedbackStore,
)
from bookfinder.storage.job_queue import (
    RECOMMEND,
    AlsoDo,
    InMemoryJobQueue,
    JobQueue,
    PostgresJobQueue,
    create_jobs_login,
)
from bookfinder.storage.picks import InMemoryPickStore, PickStore, PostgresPickStore
from bookfinder.storage.reading_log import (
    InMemoryReadingLog,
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
    anthropic: anthropic.Anthropic | None  # only when this app runs the recommender itself
    hardcover: HardcoverClient | None  # None: sync and catalog search are off
    sync_status: SyncStatus
    suggest_limiter: RateLimiter = field(default_factory=lambda: RateLimiter(limit=5, window=3600))

    @property
    def recommender_on(self) -> bool:
        """Is anyone taking recommend jobs: the separate service, or this app?"""
        return settings.recommender_service or self.anthropic is not None


def ask_for_picks_on_new_book(jobs: JobQueue) -> AlsoDo | None:
    """New picks only after a newly logged book, so a quiet month costs nothing."""
    days = settings.recommend_min_days
    if days is None:
        return None
    return lambda conn: jobs.enqueue(
        RECOMMEND, dedupe_key=RECOMMEND, delay=SETTLE, min_gap=timedelta(days=days), conn=conn
    )


def make_reading_log(on_new_book: AlsoDo | None) -> ReadingLog:
    if settings.database_url:
        log = PostgresReadingLog(settings.database_url, on_new_book)
        log.init_schema()
        if settings.jobs_db_password:
            create_jobs_login(settings.database_url, settings.jobs_db_password)
        return log
    logger.warning("BOOKFINDER_DATABASE_URL not set: reading log is in memory only")
    return InMemoryReadingLog(on_new_book)


def make_claude() -> anthropic.Anthropic | None:
    """None when the recommender runs as its own service: then only that one holds the key."""
    if settings.recommender_service or not os.environ.get("ANTHROPIC_API_KEY"):
        return None
    return make_client()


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
        anthropic=make_claude(),
        hardcover=hardcover,
        sync_status=SyncStatus(enabled=hardcover is not None, auto_minutes=auto),
    )
