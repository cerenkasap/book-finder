"""Work that runs off the request path: Hardcover sync and the recommender agent.

The sync runs on a timer. The recommender runs from the job queue (storage/job_queue.py),
which gives it retries with a limit and stops two runs from overlapping. In production a
separate service takes those jobs (recommender_service.py).
"""

from __future__ import annotations

import asyncio
import logging
import threading
from datetime import UTC, datetime
from functools import partial

from bookfinder import tracing
from bookfinder.agent.recommender import RunResult
from bookfinder.config import settings
from bookfinder.integrations.book_details import enrich_suggestions
from bookfinder.integrations.covers import fill_spine_colors
from bookfinder.integrations.hardcover import HardcoverClient, SyncResult, ping_heartbeat, sync
from bookfinder.integrations.notify import Push, log_undelivered, queue_push, send_push
from bookfinder.library import LoggedBook
from bookfinder.recommend_job import (
    FriendsBook,
    RecommendInputs,
    recommend_handler,
    tell_me_it_failed,
)
from bookfinder.services import Services, SyncStatus
from bookfinder.storage.job_queue import NOTIFY, RECOMMEND
from bookfinder.storage.reading_log import ReadingLog
from bookfinder.storage.suggestions import SuggestionStore
from bookfinder.worker import start_worker_thread

logger = logging.getLogger("bookfinder.jobs")


# ------------------------------------------------------------------ Hardcover sync


def run_sync(
    client: HardcoverClient,
    log: ReadingLog,
    status: SyncStatus,
    *,
    full: bool = False,
    suggestions: SuggestionStore | None = None,
) -> SyncResult:
    """One sync plus bookkeeping, shared by the button and the timer."""
    status.last_run_at = datetime.now(UTC)
    try:
        with tracing.tracer.start_as_current_span("hardcover sync") as span:
            result = sync(client, log, full=full)
            span.set_attributes({"books.fetched": result.fetched, "books.new": result.created})
    except Exception as exc:
        status.last_error = str(exc)[:300]
        raise
    status.last_result, status.last_error = result, None
    ping_heartbeat(settings.heartbeat_url, result)
    try:
        fill_spine_colors(log)
    except Exception:  # cosmetic; never fail a sync over it
        logger.exception("cover colours failed")
    if suggestions is not None:
        try:
            enrich_suggestions(suggestions, client)
        except Exception:  # cosmetic too
            logger.exception("suggestion details failed")
    return result


async def sync_forever(services: Services, minutes: int) -> None:
    """Background loop. sync() is blocking I/O, so it runs in a worker thread."""
    assert services.hardcover is not None
    while True:
        try:
            await asyncio.to_thread(
                run_sync,
                services.hardcover,
                services.reading_log,
                services.sync_status,
                suggestions=services.suggestions,
            )
        except Exception:  # keep the loop alive; the next run retries
            logger.exception("hardcover sync failed")
        await asyncio.sleep(minutes * 60)


# ------------------------------------------------------------------ recommender


class LocalWebApp:
    """The web app's side of a recommend job: it owns the books and the picks."""

    def __init__(self, services: Services) -> None:
        self.services = services

    def inputs(self) -> RecommendInputs:
        return RecommendInputs(
            books=[
                LoggedBook.model_validate(
                    b.model_dump() | {"finished_on": b.finished_on.isoformat()}
                )
                for b in self.services.reading_log.recent(1000)
            ],
            friends=[
                FriendsBook(title=s.title, author=s.author)
                for status in ("approved", "pending")
                for s in self.services.suggestions.by_status(status, limit=50)
            ],
        )

    def deliver(self, job_id: int, result: RunResult) -> None:
        titles = "\n".join(f"{p.title} by {p.author}" for p in result.picks)
        news = Push(title="New picks for you 📚", message=titles)
        self.services.picks.replace(
            result.picks,
            result,
            job_id=job_id,
            also=lambda conn: queue_push(self.services.jobs, news, conn) if titles else None,
        )


def start_local_workers(services: Services, stop: threading.Event) -> None:
    """Take the jobs that have no service of their own, so the app also works by itself."""
    queue = services.jobs
    if services.anthropic is not None:
        web = LocalWebApp(services)
        handler = recommend_handler(queue, web, services.anthropic, services.hardcover)
        start_worker_thread(queue, RECOMMEND, handler, partial(tell_me_it_failed, queue), stop)
    if not settings.notifier_service:
        start_worker_thread(queue, NOTIFY, send_push, log_undelivered, stop)
