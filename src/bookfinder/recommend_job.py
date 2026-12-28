"""What a "recommend" job does: get the books, run the agent, keep its answer, deliver it.

The job doesn't care where the books live. ``WebApp`` is the only door to them: over HTTP
from the recommender service (recommender_service.py), or by plain function calls when the
web app runs the job itself (jobs.py, for local use and tests).
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from typing import Protocol

import anthropic
from pydantic import BaseModel

from bookfinder.agent.recommender import Catalog, RunResult, recommend
from bookfinder.integrations.notify import Push, queue_push
from bookfinder.library import LoggedBook
from bookfinder.storage.db import through_outage
from bookfinder.storage.job_queue import Job, JobQueue
from bookfinder.worker import ClaimLost, PermanentError

logger = logging.getLogger("bookfinder.recommend_job")

# Our mistake, not a bad moment: wrong key, no access, no credit, unknown model.
CANT_RETRY = (
    anthropic.AuthenticationError,
    anthropic.PermissionDeniedError,
    anthropic.BadRequestError,
    anthropic.NotFoundError,
)


class FriendsBook(BaseModel):
    """Title and author only: names and notes are typed by visitors, so they stay out."""

    title: str
    author: str | None


class RecommendInputs(BaseModel):
    """Everything the agent may see, and nothing else."""

    books: list[LoggedBook]
    friends: list[FriendsBook]


class WebApp(Protocol):
    """The web app owns the books and the picks; the recommender asks and hands back."""

    def inputs(self) -> RecommendInputs: ...
    def deliver(self, job_id: int, result: RunResult) -> None:
        """Must be safe to repeat: the same job may be delivered twice."""
        ...


def make_picks(
    client: anthropic.Anthropic, inputs: RecommendInputs, catalog: Catalog | None
) -> RunResult:
    """One agent run over the current log. This is the slow part that costs money."""
    try:
        result = recommend(client, inputs.books, [f.model_dump() for f in inputs.friends], catalog)
    except CANT_RETRY as exc:
        raise PermanentError(f"Claude API error: {exc.message}") from exc
    logger.info(
        "recommender picks=%d dropped=%d tool_calls=%d tokens_in=%d cached=%d tokens_out=%d",
        len(result.picks), len(result.dropped_already_read), result.tool_calls,
        result.input_tokens, result.cache_read_tokens, result.output_tokens,
    )  # fmt: skip
    return result


def recommend_handler(
    queue: JobQueue, web: WebApp, client: anthropic.Anthropic, catalog: Catalog | None
) -> Callable[[Job], None]:
    """The function the worker calls for each job. Safe to repeat."""

    def handle(job: Job) -> None:
        if job.result is not None:  # an earlier attempt already paid for this answer
            result = RunResult.model_validate(job.result)
        else:
            result = make_picks(client, web.inputs(), catalog)
            answer = result.model_dump(mode="json")
            # This answer is paid for, so don't lose it to a database restart.
            if not through_outage(lambda: queue.save_result(job, answer)):
                raise ClaimLost
            job.result = answer  # from here on, trying again is free
        web.deliver(job.id, result)

    return handle


def tell_me_it_failed(queue: JobQueue, job: Job) -> None:
    error = job.error or "unknown error"
    queue_push(queue, Push(title="Couldn't get new picks", message=error, tags=["warning"]))
