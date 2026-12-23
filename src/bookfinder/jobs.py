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

import anthropic

from bookfinder.agent.recommender import RunResult
from bookfinder.config import settings
from bookfinder.integrations.book_details import enrich_suggestions
from bookfinder.integrations.covers import fill_spine_colors
from bookfinder.integrations.hardcover import HardcoverClient, SyncResult, ping_heartbeat, sync
from bookfinder.integrations.notify import push
from bookfinder.library import LoggedBook
from bookfinder.recommend_job import (
    FriendsBook,
    RecommendInputs,
    recommend_handler,
    tell_me_it_failed,
)
from bookfinder.services import Services, SyncStatus
from bookfinder.storage.job_queue import RECOMMEND
from bookfinder.storage.reading_log import ReadingLog
from bookfinder.storage.suggestions import SuggestionStore
from bookfinder.worker import work_forever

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
        result = sync(client, log, full=full)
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
        self.services.picks.replace(result.picks, result, job_id=job_id)
        if result.picks:
            titles = "\n".join(f"{p.title} by {p.author}" for p in result.picks)
            push("New picks for you 📚", titles)


def start_recommend_worker(
    services: Services, client: anthropic.Anthropic, stop: threading.Event
) -> threading.Thread:
    """Run recommend jobs inside the web app, when there is no separate recommender service.

    A daemon thread: a restart doesn't wait for it. A job cut off this way is retried.
    """
    handler = recommend_handler(services.jobs, LocalWebApp(services), client, services.hardcover)
    thread = threading.Thread(
        target=work_forever,
        args=(services.jobs, RECOMMEND, handler, tell_me_it_failed, stop),
        name="recommend-worker",
        daemon=True,
    )
    thread.start()
    return thread
