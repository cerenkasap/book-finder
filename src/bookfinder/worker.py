"""The worker loop: take a job from the queue, run its handler, record how it went.

It knows nothing about books or Claude. A handler is a function that takes a job; it
raises PermanentError when trying again can't help (a wrong API key, say), and any other
exception means "try again later".
"""

from __future__ import annotations

import logging
import signal
import threading
from collections.abc import Callable
from datetime import timedelta

from opentelemetry.trace import Span, SpanKind, StatusCode

from bookfinder import tracing
from bookfinder.storage.db import through_outage
from bookfinder.storage.job_queue import LEASE, REPLACED, Job, JobQueue, max_attempts

logger = logging.getLogger("bookfinder.worker")

# Wait before the 2nd, 3rd and later attempts. Growing gaps give a struggling service time to
# recover; the last one repeats.
BACKOFF = (timedelta(minutes=1), timedelta(minutes=10), timedelta(hours=1))
MAX_WAIT_WITH_RESULT = timedelta(minutes=10)
RENEW_EVERY = LEASE / 5

Handler = Callable[[Job], None]


def wait_before_retry(job: Job) -> timedelta:
    wait = BACKOFF[min(job.attempts, len(BACKOFF)) - 1]
    # The result is saved and only needs handing over, which costs nothing: ask more often.
    return wait if job.result is None else min(wait, MAX_WAIT_WITH_RESULT)


class PermanentError(Exception):
    """Retrying can't fix this, so the job fails at once."""


class ClaimLost(Exception):
    """Another worker has taken the job over; drop this run without touching anything."""


def _keep_claim(queue: JobQueue, job: Job, finished: threading.Event) -> None:
    """Renew the claim while the handler works, so a slow job isn't mistaken for a crash."""
    while not finished.wait(RENEW_EVERY.total_seconds()):
        try:
            if not queue.renew(job):
                return
        except Exception:  # a database hiccup; the next renewal may still be in time
            logger.exception("could not renew job id=%d", job.id)


def work_once(
    queue: JobQueue, kind: str, handler: Handler, on_failed: Callable[[Job], None]
) -> bool:
    """Run at most one job. Returns False when there was nothing to do.

    on_failed is called once a job is given up on, to tell someone.
    """
    for dead in queue.fail_abandoned(kind):
        # Its worker died and took its span along, so say here how the job ended.
        with tracing.tracer.start_as_current_span(
            f"{kind} job abandoned", tracing.resume(dead.trace)
        ) as span:
            span.set_status(StatusCode.ERROR)
            on_failed(dead)
    job = queue.claim(kind)
    if job is None:
        return False
    logger.info(
        "job start id=%d kind=%s attempt=%d trace=%s",
        job.id, kind, job.attempts, tracing.trace_id(job.trace),
    )  # fmt: skip
    # Joins the trace of whoever asked for the job. A retry is one more span in it.
    with tracing.tracer.start_as_current_span(
        f"{kind} job", tracing.resume(job.trace), kind=SpanKind.CONSUMER
    ) as span:
        span.set_attributes({"job.id": job.id, "job.attempt": job.attempts})
        _run(queue, job, handler, on_failed, span)
    return True


def _run(
    queue: JobQueue, job: Job, handler: Handler, on_failed: Callable[[Job], None], span: Span
) -> None:
    finished = threading.Event()
    threading.Thread(target=_keep_claim, args=(queue, job, finished), daemon=True).start()
    try:
        handler(job)
    except ClaimLost as exc:
        logger.warning("job lost id=%d: another worker has it", job.id)
        tracing.failed(span, exc)
    except Exception as exc:
        logger.exception("job error id=%d attempt=%d", job.id, job.attempts)
        tracing.failed(span, exc)
        give_up = isinstance(exc, PermanentError) or job.attempts >= max_attempts(job)
        retry_in = None if give_up else wait_before_retry(job)
        error = str(exc)[:300] or type(exc).__name__
        ended = through_outage(lambda: queue.retry_or_fail(job, error, retry_in))
        if ended is not None and ended.status == "failed" and ended.error != REPLACED:
            on_failed(ended)
    else:
        if through_outage(lambda: queue.complete(job)):
            logger.info("job done id=%d", job.id)
    finally:
        finished.set()


def work_forever(
    queue: JobQueue,
    kind: str,
    handler: Handler,
    on_failed: Callable[[Job], None],
    stop: threading.Event,
    poll_seconds: float = 5,
) -> None:
    """Nothing that goes wrong in one round may end the loop: log it and carry on."""
    logger.info("waiting for jobs kind=%s", kind)
    while not stop.is_set():
        try:
            worked = work_once(queue, kind, handler, on_failed)
        except Exception:
            logger.exception("worker round failed (is the database up?)")
            worked = False
        if not worked:
            stop.wait(poll_seconds)
    logger.info("stopped kind=%s", kind)


def stop_on_sigterm() -> threading.Event:
    """For a worker with its own process. On a deploy Docker sends SIGTERM: finish the job in
    hand, then leave."""
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    stop = threading.Event()
    signal.signal(signal.SIGTERM, lambda *_: stop.set())
    signal.signal(signal.SIGINT, lambda *_: stop.set())
    return stop


def start_worker_thread(
    queue: JobQueue,
    kind: str,
    handler: Handler,
    on_failed: Callable[[Job], None],
    stop: threading.Event,
) -> None:
    """A worker inside another process, when it has no service of its own.

    A daemon thread: a restart doesn't wait for it. A job cut off this way is retried.
    """
    threading.Thread(
        target=work_forever,
        args=(queue, kind, handler, on_failed, stop),
        name=f"{kind}-worker",
        daemon=True,
    ).start()
