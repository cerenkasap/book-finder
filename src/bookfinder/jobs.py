"""Work that runs off the request path: Hardcover sync and the recommender agent.

The sync runs on a timer. The recommender runs from the job queue (storage/job_queue.py),
which gives it retries with a limit and stops two runs from overlapping.
"""

from __future__ import annotations

import asyncio
import logging
import threading
from datetime import UTC, datetime
from functools import partial

import anthropic

from bookfinder.agent.recommender import RunResult, recommend
from bookfinder.config import settings
from bookfinder.integrations.book_details import enrich_suggestions
from bookfinder.integrations.covers import fill_spine_colors
from bookfinder.integrations.hardcover import HardcoverClient, SyncResult, ping_heartbeat, sync
from bookfinder.integrations.notify import push
from bookfinder.library import LoggedBook
from bookfinder.services import RECOMMEND, Services, SyncStatus
from bookfinder.storage.job_queue import Job
from bookfinder.storage.reading_log import ReadingLog
from bookfinder.storage.suggestions import SuggestionStore
from bookfinder.worker import ClaimLost, PermanentError, work_forever

logger = logging.getLogger("bookfinder.jobs")

# Our mistake, not a bad moment: wrong key, no access, no credit, unknown model.
CANT_RETRY = (
    anthropic.AuthenticationError,
    anthropic.PermissionDeniedError,
    anthropic.BadRequestError,
    anthropic.NotFoundError,
)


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


def make_picks(services: Services) -> RunResult:
    """One agent run over the current log. This is the slow part that costs money."""
    if services.anthropic is None:
        raise PermanentError("Set ANTHROPIC_API_KEY to enable picks")
    books = [
        LoggedBook.model_validate(b.model_dump() | {"finished_on": b.finished_on.isoformat()})
        for b in services.reading_log.recent(1000)
    ]
    friends = [  # titles only: names and notes are typed by visitors, so they stay out
        {"title": s.title, "author": s.author}
        for status in ("approved", "pending")
        for s in services.suggestions.by_status(status, limit=50)
    ]
    try:
        result = recommend(services.anthropic, books, friends, services.hardcover)
    except CANT_RETRY as exc:
        raise PermanentError(f"Claude API error: {exc.message}") from exc
    logger.info(
        "recommender picks=%d dropped=%d tool_calls=%d tokens_in=%d cached=%d tokens_out=%d",
        len(result.picks), len(result.dropped_already_read), result.tool_calls,
        result.input_tokens, result.cache_read_tokens, result.output_tokens,
    )  # fmt: skip
    return result


def handle_recommend(services: Services, job: Job) -> None:
    """Run the agent, keep its answer, then deliver it. Safe to repeat."""
    if job.result is not None:  # an earlier attempt already paid for this answer
        result = RunResult.model_validate(job.result)
    else:
        result = make_picks(services)
        if not services.jobs.save_result(job, result.model_dump(mode="json")):
            raise ClaimLost
    services.picks.replace(result.picks, result, job_id=job.id)
    if result.picks:
        push("New picks for you 📚", "\n".join(f"{p.title} by {p.author}" for p in result.picks))


def tell_me_it_failed(job: Job) -> None:
    push("Couldn't get new picks", job.error or "unknown error", tags="warning")


def start_recommend_worker(services: Services, stop: threading.Event) -> threading.Thread:
    """A daemon thread: a restart doesn't wait for it. A job cut off this way is retried."""
    thread = threading.Thread(
        target=work_forever,
        args=(services.jobs, RECOMMEND, partial(handle_recommend, services), tell_me_it_failed),
        kwargs={"stop": stop},
        name="recommend-worker",
        daemon=True,
    )
    thread.start()
    return thread
