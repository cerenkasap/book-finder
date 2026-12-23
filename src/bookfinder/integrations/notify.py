"""Phone pushes through ntfy (https://ntfy.sh).

Two halves. ``queue_push`` is for anyone with news: it adds a "notify" job and returns at
once, so a slow or broken ntfy never touches a visitor's request. ``send_push`` is for the
worker that takes those jobs (notifier_service.py) and raises when ntfy can't be reached, so
the queue tries again.
"""

from __future__ import annotations

import logging
from typing import Any

import httpx
import psycopg
from pydantic import BaseModel

from bookfinder.config import settings
from bookfinder.storage.job_queue import NOTIFY, Job, JobQueue
from bookfinder.worker import PermanentError

logger = logging.getLogger("bookfinder.integrations.notify")


class Push(BaseModel):
    title: str
    message: str
    click: str | None = None  # opened when you tap the notification
    tags: list[str] = ["books"]


def queue_push(queue: JobQueue, push: Push, conn: psycopg.Connection[Any] | None = None) -> None:
    """With conn, the push is saved in the same transaction as the news it is about."""
    queue.enqueue(NOTIFY, push.model_dump(), conn=conn)


def send_push(job: Job) -> None:
    """The handler for "notify" jobs."""
    if not settings.ntfy_topic:
        logger.info("no ntfy topic set: dropped notification id=%d", job.id)
        return
    push = Push.model_validate(job.payload)
    res = httpx.post(
        settings.ntfy_server,
        json={
            "topic": settings.ntfy_topic,
            "title": push.title,
            "message": push.message,
            "tags": push.tags,
            # Sent twice after a badly timed crash? Same id, so the phone shows it once.
            "sequence_id": f"bookfinder-{job.id}",
        }
        | ({"click": push.click} if push.click else {}),
        timeout=10,
    )
    if 400 <= res.status_code < 500 and res.status_code != 429:  # 429: too many, try later
        raise PermanentError(f"ntfy refused: {res.status_code} {res.text[:200]}")
    res.raise_for_status()


def log_undelivered(job: Job) -> None:
    """Nobody to tell: telling is what failed."""
    logger.error("notification id=%d was never delivered: %s", job.id, job.error)
