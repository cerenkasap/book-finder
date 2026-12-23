"""Work that runs off the request path: Hardcover sync and the recommender agent.

Each job is a plain function (easy to test and to call from a button) plus a small
``*_forever`` loop that the app starts at boot.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime, timedelta

from bookfinder.agent.recommender import RunResult, recommend
from bookfinder.config import settings
from bookfinder.integrations.book_details import enrich_suggestions
from bookfinder.integrations.covers import fill_spine_colors
from bookfinder.integrations.hardcover import HardcoverClient, SyncResult, ping_heartbeat, sync
from bookfinder.integrations.notify import push
from bookfinder.library import LoggedBook
from bookfinder.services import Services, SyncStatus
from bookfinder.storage.picks import SavedPicks
from bookfinder.storage.reading_log import FinishedBook, ReadingLog
from bookfinder.storage.suggestions import SuggestionStore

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


def run_recommender(services: Services) -> RunResult:
    """One agent run over the current log; saves the picks and pings your phone."""
    if services.anthropic is None:
        raise RuntimeError("Set ANTHROPIC_API_KEY to enable picks")
    books = [
        LoggedBook.model_validate(b.model_dump() | {"finished_on": b.finished_on.isoformat()})
        for b in services.reading_log.recent(1000)
    ]
    friends = [  # titles only: names and notes are typed by visitors, so they stay out
        {"title": s.title, "author": s.author}
        for status in ("approved", "pending")
        for s in services.suggestions.by_status(status, limit=50)
    ]
    result = recommend(services.anthropic, books, friends, services.hardcover)
    services.picks.replace(result.picks, result)
    logger.info(
        "recommender picks=%d dropped=%d tool_calls=%d tokens_in=%d cached=%d tokens_out=%d",
        len(result.picks), len(result.dropped_already_read), result.tool_calls,
        result.input_tokens, result.cache_read_tokens, result.output_tokens,
    )  # fmt: skip
    if result.picks:
        push("New picks for you 📚", "\n".join(f"{p.title} by {p.author}" for p in result.picks))
    return result


def picks_due(
    saved: SavedPicks | None, books: list[FinishedBook], now: datetime, min_days: int
) -> bool:
    """New picks only after a newly logged book, so a quiet month costs nothing."""
    if not books:
        return False
    if saved is None:
        return True
    newest = max(b.created_at for b in books)
    return newest > saved.run_at and now - saved.run_at >= timedelta(days=min_days)


async def recommend_forever(services: Services, min_days: int) -> None:
    """Check every hour whether a new book has been logged since the last picks."""
    while True:
        books = services.reading_log.recent(1000)
        if picks_due(services.picks.latest(), books, datetime.now(UTC), min_days):
            try:
                await asyncio.to_thread(run_recommender, services)
            except Exception:
                logger.exception("recommender failed")
        await asyncio.sleep(3600)
