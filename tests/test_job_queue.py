"""The job queue and worker, broken on purpose: crashes, retries, duplicates, late workers.

Every queue test runs twice: in memory, and against real Postgres when
BOOKFINDER_TEST_DATABASE_URL is set (CI does this).
"""

import os
import threading
from collections.abc import Iterator
from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace
from typing import Any, cast

import httpx2
import psycopg
import psycopg.errors
import pytest
from psycopg.conninfo import make_conninfo

from bookfinder import recommend_job
from bookfinder.agent.recommender import Pick, RunResult
from bookfinder.config import settings
from bookfinder.jobs import LocalWebApp
from bookfinder.services import Services, ask_for_picks_on_new_book
from bookfinder.storage.job_queue import (
    NOTIFY,
    RECOMMEND,
    REPLACED,
    InMemoryJobQueue,
    Job,
    JobQueue,
    PostgresJobQueue,
    create_jobs_login,
)
from bookfinder.storage.picks import InMemoryPickStore, PostgresPickStore
from bookfinder.storage.reading_log import FinishedBookIn, InMemoryReadingLog, PostgresReadingLog
from bookfinder.storage.suggestions import InMemorySuggestionStore
from bookfinder.worker import PermanentError, work_forever, work_once

URL = os.environ.get("BOOKFINDER_TEST_DATABASE_URL")
needs_postgres = pytest.mark.skipif(URL is None, reason="BOOKFINDER_TEST_DATABASE_URL not set")
PAST = datetime(2020, 1, 1, tzinfo=UTC)


@pytest.fixture(params=["memory", pytest.param("postgres", marks=needs_postgres)])
def queue(request: pytest.FixtureRequest) -> JobQueue:
    if request.param == "memory":
        return InMemoryJobQueue()
    assert URL is not None
    PostgresReadingLog(URL).init_schema()
    with psycopg.connect(URL) as conn:
        conn.execute("TRUNCATE jobs, finished_books, picks, pick_runs RESTART IDENTITY")
    return PostgresJobQueue(URL)


def change(queue: JobQueue, job_id: int, **columns: datetime) -> None:
    """Move a job's clock, instead of sleeping."""
    if isinstance(queue, InMemoryJobQueue):
        queue._jobs[job_id] = queue._jobs[job_id].model_copy(update=columns)
        return
    with psycopg.connect(URL or "") as conn:
        for name, value in columns.items():
            conn.execute(f"UPDATE jobs SET {name} = %s WHERE id = %s", (value, job_id))  # type: ignore[arg-type]


def ask(queue: JobQueue) -> Job:
    return queue.enqueue(RECOMMEND, dedupe_key=RECOMMEND)


def claimed(queue: JobQueue) -> Job:
    job = queue.claim(RECOMMEND)
    assert job is not None
    return job


def current(queue: JobQueue, job: Job) -> Job:
    now = queue.get(job.id)
    assert now is not None
    return now


# ------------------------------------------------------------------ the queue


def test_waiting_jobs_are_shared_but_a_running_one_is_not(queue: JobQueue) -> None:
    first = ask(queue)
    assert ask(queue).id == first.id  # three books in a week: one run
    running = claimed(queue)
    later = ask(queue)  # a book finished during a run needs a fresh look at the log
    assert later.id != running.id
    assert ask(queue).id == later.id


def test_notifications_without_a_key_are_never_merged(queue: JobQueue) -> None:
    assert queue.enqueue(NOTIFY).id != queue.enqueue(NOTIFY).id


def test_only_one_worker_gets_a_job(queue: JobQueue) -> None:
    ask(queue)
    got: list[Job | None] = []
    start = threading.Barrier(8)

    def worker() -> None:
        start.wait()
        got.append(queue.claim(RECOMMEND))

    threads = [threading.Thread(target=worker) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(got) == 8 and len([j for j in got if j]) == 1


def test_delay_and_gap_after_the_last_run(queue: JobQueue) -> None:
    job = queue.enqueue(RECOMMEND, dedupe_key=RECOMMEND, delay=timedelta(minutes=2))
    assert queue.claim(RECOMMEND) is None  # not yet
    assert ask(queue).id == job.id  # the button joins it and brings it forward
    assert queue.complete(claimed(queue))
    tomorrow = queue.enqueue(RECOMMEND, dedupe_key=RECOMMEND, min_gap=timedelta(days=1))
    assert tomorrow.run_at > datetime.now(UTC) + timedelta(hours=23)


def test_a_crashed_workers_job_is_taken_again_and_the_late_worker_is_refused(
    queue: JobQueue,
) -> None:
    job = ask(queue)
    stuck = claimed(queue)
    assert queue.claim(RECOMMEND) is None  # still held
    change(queue, job.id, lease_until=PAST)  # it stopped renewing
    second = claimed(queue)
    assert second.id == job.id and second.attempts == 2
    # The stuck worker wakes up: nothing it does counts any more.
    assert not queue.renew(stuck)
    assert not queue.save_result(stuck, {"picks": []})
    assert not queue.complete(stuck)
    assert queue.retry_or_fail(stuck, "late", None) is None
    assert queue.complete(second)


def test_a_job_that_keeps_killing_its_worker_is_given_up_on(queue: JobQueue) -> None:
    job = ask(queue)
    for _ in range(3):
        claimed(queue)
        change(queue, job.id, lease_until=PAST)
    assert queue.claim(RECOMMEND) is None
    told: list[Job] = []
    assert not work_once(queue, RECOMMEND, lambda j: None, told.append)
    assert [j.id for j in told] == [job.id] and current(queue, job).status == "failed"


def test_a_failed_run_steps_aside_for_a_newer_job(queue: JobQueue) -> None:
    ask(queue)
    old = claimed(queue)
    ask(queue)
    ended = queue.retry_or_fail(old, "boom", timedelta(minutes=1))
    assert ended is not None and (ended.status, ended.error) == ("failed", REPLACED)


# ------------------------------------------------------------------ the worker


def test_failures_are_retried_three_times_then_reported_once(queue: JobQueue) -> None:
    """Before the queue, a failed run started again every hour, for ever, at $0.15 each."""
    job, runs, told = ask(queue), [], []

    def broken(j: Job) -> None:
        runs.append(j.attempts)
        raise RuntimeError("Claude is down")

    for _ in range(5):
        work_once(queue, RECOMMEND, broken, told.append)
        change(queue, job.id, run_at=PAST)  # skip the wait
    assert runs == [1, 2, 3]
    assert len(told) == 1 and told[0].error == "Claude is down"


def test_retry_waits(queue: JobQueue) -> None:
    job = ask(queue)

    def broken(j: Job) -> None:
        raise RuntimeError("busy")

    work_once(queue, RECOMMEND, broken, print)
    after = current(queue, job)
    assert after.status == "waiting" and after.run_at > datetime.now(UTC) + timedelta(seconds=30)


def test_permanent_errors_are_not_retried(queue: JobQueue) -> None:
    job, told = ask(queue), []

    def wrong_key(j: Job) -> None:
        raise PermanentError("wrong API key")

    work_once(queue, RECOMMEND, wrong_key, told.append)
    assert current(queue, job).status == "failed" and len(told) == 1


def test_the_loop_survives_a_database_outage() -> None:
    """Before the queue, one database error while checking for work ended the loop."""
    stop, done = threading.Event(), []

    class Flaky(InMemoryJobQueue):
        outages = 2

        def fail_abandoned(self, kind: str) -> list[Job]:
            if self.outages:
                self.outages -= 1
                raise psycopg.OperationalError("connection refused")
            return super().fail_abandoned(kind)

    queue = Flaky()
    ask(queue)

    def handler(job: Job) -> None:
        done.append(job.id)
        stop.set()

    loop = threading.Thread(
        target=work_forever, args=(queue, RECOMMEND, handler, print, stop, 0.01), daemon=True
    )
    loop.start()
    loop.join(timeout=5)
    assert done == [1] and not loop.is_alive()


# ------------------------------------------------------------------ the recommender's handler

PICK = Pick(title="Circe", author="Madeline Miller", reason="Myth, retold.")
RUN = RunResult(picks=[PICK], dropped_already_read=[], tool_calls=1, input_tokens=9,
                output_tokens=3, model="m")  # fmt: skip


@pytest.fixture
def paid_runs(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[int]]:
    """Counts agent runs, each of which would cost money."""
    runs: list[int] = []

    def fake(*args: Any, **kwargs: Any) -> RunResult:
        runs.append(1)
        return RUN

    monkeypatch.setattr(recommend_job, "recommend", fake)
    monkeypatch.setattr(settings, "ntfy_topic", None)
    yield runs


def make_handler(queue: JobQueue, picks: Any) -> Any:
    services = SimpleNamespace(
        jobs=queue,
        picks=picks,
        reading_log=InMemoryReadingLog(),
        suggestions=InMemorySuggestionStore(),
    )
    web = LocalWebApp(cast(Services, services))
    return recommend_job.recommend_handler(queue, web, cast(Any, object()), None)


def test_a_failed_delivery_does_not_pay_for_claude_twice(
    queue: JobQueue, paid_runs: list[int]
) -> None:
    class FlakyPicks(InMemoryPickStore):
        down = True

        def replace(self, *args: Any, **kwargs: Any) -> Any:
            if self.down:
                raise psycopg.OperationalError("connection refused")
            return super().replace(*args, **kwargs)

    picks = FlakyPicks()
    handler = make_handler(queue, picks)
    job = ask(queue)
    work_once(queue, RECOMMEND, handler, print)
    picks.down = False
    change(queue, job.id, run_at=PAST)
    work_once(queue, RECOMMEND, handler, print)
    saved = picks.latest()
    assert saved is not None and saved.picks == [PICK]
    assert current(queue, job).status == "done" and len(paid_runs) == 1


def test_delivering_the_same_job_twice_keeps_the_run(queue: JobQueue) -> None:
    """My votes are tied to run_at, so a repeat must not move it."""
    picks = InMemoryPickStore() if isinstance(queue, InMemoryJobQueue) else PostgresPickStore(URL)  # type: ignore[arg-type]
    first = picks.replace([PICK], RUN, job_id=7)
    assert picks.replace([PICK], RUN, job_id=7).run_at == first.run_at
    assert picks.replace([PICK], RUN, job_id=8).run_at > first.run_at


def test_a_run_without_picks_is_not_repeated(
    queue: JobQueue, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Before the queue, an empty answer looked like "never ran" and was paid for hourly."""
    monkeypatch.setattr(recommend_job, "recommend", lambda *a: RUN.model_copy(update={"picks": []}))
    handler = make_handler(queue, InMemoryPickStore())
    ask(queue)
    assert work_once(queue, RECOMMEND, handler, print)
    assert not work_once(queue, RECOMMEND, handler, print)


def test_a_wrong_claude_key_fails_at_once(queue: JobQueue, monkeypatch: pytest.MonkeyPatch) -> None:
    import anthropic

    def denied(*args: Any) -> RunResult:
        request = httpx2.Request("POST", "https://api.anthropic.com/v1/messages")
        response = httpx2.Response(401, request=request)
        raise anthropic.AuthenticationError("invalid x-api-key", response=response, body=None)

    monkeypatch.setattr(recommend_job, "recommend", denied)
    handler = make_handler(queue, InMemoryPickStore())
    job, told = ask(queue), []
    work_once(queue, RECOMMEND, handler, told.append)
    assert current(queue, job).attempts == 1 and "invalid x-api-key" in str(told[0].error)


# ------------------------------------------------------------------ a new book asks for picks


def test_only_new_books_ask_for_picks(queue: JobQueue, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "recommend_min_days", 1)
    hook = ask_for_picks_on_new_book(queue)
    log = (
        InMemoryReadingLog(hook)
        if isinstance(queue, InMemoryJobQueue)
        else PostgresReadingLog(URL or "", hook)
    )
    assert queue.latest(RECOMMEND) is None
    dune = FinishedBookIn(title="Dune", author="Frank Herbert", finished_on=date(2026, 1, 2),
                          source="hardcover", hardcover_id=1)  # fmt: skip
    log.upsert_synced(dune)
    job = queue.latest(RECOMMEND)
    assert job is not None and job.run_at > datetime.now(UTC) + timedelta(minutes=1)
    change(queue, job.id, run_at=PAST)
    assert queue.complete(claimed(queue))
    log.upsert_synced(dune.model_copy(update={"rating": 5}))  # an edit, not a new book
    log.add(dune)  # a duplicate
    latest = queue.latest(RECOMMEND)
    assert latest is not None and latest.id == job.id
    log.add(FinishedBookIn(title="Circe", author="Madeline Miller"))
    latest = queue.latest(RECOMMEND)
    assert latest is not None and latest.id != job.id


def test_no_automatic_picks_when_turned_off(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "recommend_min_days", None)
    assert ask_for_picks_on_new_book(InMemoryJobQueue()) is None


@needs_postgres
def test_a_book_and_its_job_are_saved_together_or_not_at_all() -> None:
    assert URL is not None

    def broken(conn: Any) -> None:
        raise RuntimeError("could not queue")

    log = PostgresReadingLog(URL, broken)
    log.init_schema()
    with psycopg.connect(URL) as conn:
        conn.execute("TRUNCATE finished_books")
    with pytest.raises(RuntimeError):
        log.add(FinishedBookIn(title="Dune", author="Frank Herbert"))
    assert log.recent() == []


# ------------------------------------------------------------------ is anyone working?


def test_overdue_spots_a_missing_worker(queue: JobQueue) -> None:
    late = timedelta(minutes=15)
    assert not queue.overdue(RECOMMEND, late)
    job = ask(queue)
    assert not queue.overdue(RECOMMEND, late)  # just asked
    change(queue, job.id, run_at=PAST)
    assert queue.overdue(RECOMMEND, late)
    claimed(queue)
    assert not queue.overdue(RECOMMEND, late)  # someone has it
    change(queue, job.id, lease_until=PAST)
    assert queue.overdue(RECOMMEND, late)  # and then died


@needs_postgres
def test_the_workers_login_can_use_jobs_and_nothing_else() -> None:
    assert URL is not None
    PostgresReadingLog(URL).init_schema()
    with psycopg.connect(URL) as conn:
        conn.execute("TRUNCATE jobs")
    create_jobs_login(URL, "first")
    create_jobs_login(URL, "it's changed")  # runs at every start
    worker_url = make_conninfo(URL, user="bookfinder_jobs", password="it's changed")
    worker = PostgresJobQueue(worker_url)
    ask(PostgresJobQueue(URL))
    job = claimed(worker)
    assert worker.enqueue(NOTIFY).kind == NOTIFY  # the recommender reports failures
    assert worker.renew(job) and worker.save_result(job, {"picks": []}) and worker.complete(job)
    for private in ("finished_books", "suggestions", "picks"):
        with (
            psycopg.connect(worker_url) as conn,
            pytest.raises(psycopg.errors.InsufficientPrivilege),
        ):
            conn.execute(cast(Any, f"SELECT * FROM {private}"))
