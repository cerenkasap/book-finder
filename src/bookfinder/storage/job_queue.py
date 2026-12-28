"""The job queue: a Postgres table of work to do, so slow work never runs inside a request.

Think of it as the task table behind a batch scheduler. A job goes
waiting -> running -> done, or back to waiting for a retry, or to failed.

Three rules make it safe:
- **Saved together.** ``enqueue(conn=...)`` joins the caller's transaction, so a new book
  and its job are both stored or neither is.
- **One worker per job.** ``FOR UPDATE SKIP LOCKED`` lets workers claim at the same time
  without taking the same row.
- **Claims expire.** A worker holds a job for LEASE and keeps renewing it. If it crashes,
  the claim runs out and the job is taken again. Each claim has its own token, so a stuck
  worker that wakes up late can no longer change the job.

So a job can run more than once ("at least once" delivery), and every handler must be
safe to repeat.
"""

from __future__ import annotations

import threading
import uuid
from collections.abc import Callable
from contextlib import nullcontext
from datetime import UTC, datetime, timedelta
from typing import Any, Literal, Protocol

import psycopg
import psycopg.errors
from psycopg import sql
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from pydantic import BaseModel

from bookfinder import tracing
from bookfinder.storage.db import connect

JobStatus = Literal["waiting", "running", "done", "failed"]

RECOMMEND = "recommend"  # the job kind, and its dedupe key: one waiting run is enough
NOTIFY = "notify"

# How long a crashed worker's job sits idle. Workers renew every 12 s (worker.py), so a
# healthy one has to miss four renewals in a row to lose its job.
LEASE = timedelta(minutes=1)
# A recommender run costs money, so it gives up early. A ping is free and worth more patience:
# with the waits in worker.py, about three hours.
MAX_ATTEMPTS = {RECOMMEND: 3, NOTIFY: 6}
# Once the result is saved, only the free part (delivery) is left. With at most ten minutes
# between tries (worker.py), this is about six hours.
MAX_ATTEMPTS_WITH_RESULT = 40
REPLACED = "a newer job took over"


# Extra work to do in the same transaction as a save (None in memory). If it fails, nothing is
# saved, so there is never news without its notification or a book without its job.
AlsoDo = Callable[[psycopg.Connection[Any] | None], object]


class Job(BaseModel):
    id: int
    kind: str
    payload: dict[str, Any] = {}
    dedupe_key: str | None = None
    status: JobStatus = "waiting"
    run_at: datetime  # not before this time
    attempts: int = 0
    claim: uuid.UUID | None = None
    lease_until: datetime | None = None
    result: dict[str, Any] | None = None  # saved before delivery, so a retry can reuse it
    error: str | None = None
    trace: str | None = None  # which request or sync asked for it (tracing.py)
    created_at: datetime
    finished_at: datetime | None = None


def max_attempts(job: Job) -> int:
    return MAX_ATTEMPTS[job.kind] if job.result is None else MAX_ATTEMPTS_WITH_RESULT


class JobQueue(Protocol):
    def enqueue(
        self,
        kind: str,
        payload: dict[str, Any] | None = None,
        *,
        dedupe_key: str | None = None,
        delay: timedelta = timedelta(0),
        min_gap: timedelta = timedelta(0),
        conn: psycopg.Connection[Any] | None = None,
    ) -> Job:
        """Add a job, or join the one already waiting under the same dedupe_key.

        delay: wait at least this long from now. min_gap: wait at least this long after
        the last finished job of this kind. Joining keeps the earlier start time and
        starts the job afresh (attempts and saved result cleared), because the reason to
        run it is new.
        """
        ...

    def claim(self, kind: str) -> Job | None:
        """Take the next due job, or one whose worker stopped renewing its claim."""
        ...

    def fail_abandoned(self, kind: str) -> list[Job]:
        """Give up on jobs whose last allowed attempt ended in a crash."""
        ...

    # These four only work while the caller still holds the claim; False means it was lost.
    def renew(self, job: Job) -> bool: ...
    def save_result(self, job: Job, result: dict[str, Any]) -> bool: ...
    def complete(self, job: Job) -> bool: ...
    def retry_or_fail(self, job: Job, error: str, retry_in: timedelta | None) -> Job | None:
        """retry_in=None fails the job for good. Returns the updated job, None if lost."""
        ...

    def get(self, job_id: int) -> Job | None: ...
    def active(self, kind: str) -> Job | None:
        """The running job of this kind, if any."""
        ...

    def latest(self, kind: str) -> Job | None: ...
    def overdue(self, kind: str, by: timedelta) -> bool:
        """Is any job of this kind this late to start, or this long past an expired claim?"""
        ...


class InMemoryJobQueue:
    """Same behaviour without Postgres, for tests and zero-setup local runs."""

    def __init__(self) -> None:
        self._jobs: dict[int, Job] = {}
        self._lock = threading.Lock()  # the worker runs in its own thread

    def enqueue(
        self,
        kind: str,
        payload: dict[str, Any] | None = None,
        *,
        dedupe_key: str | None = None,
        delay: timedelta = timedelta(0),
        min_gap: timedelta = timedelta(0),
        conn: psycopg.Connection[Any] | None = None,
    ) -> Job:
        with self._lock:
            now = datetime.now(UTC)
            ended = [
                j.finished_at
                for j in self._jobs.values()
                if j.kind == kind and j.status == "done" and j.finished_at
            ]
            run_at = max(now + delay, max(ended) + min_gap if ended else now)
            for j in self._jobs.values():
                if dedupe_key and j.dedupe_key == dedupe_key and j.status == "waiting":
                    return self._set(
                        j, run_at=min(j.run_at, run_at), attempts=0, result=None, error=None
                    )
            job = Job(id=len(self._jobs) + 1, kind=kind, payload=payload or {},
                      dedupe_key=dedupe_key, run_at=run_at, trace=tracing.current(),
                      created_at=now)  # fmt: skip
            self._jobs[job.id] = job
            return job.model_copy()

    def _set(self, job: Job, **changes: Any) -> Job:
        self._jobs[job.id] = self._jobs[job.id].model_copy(update=changes)
        return self._jobs[job.id].model_copy()

    def _held(self, job: Job) -> bool:
        now = self._jobs.get(job.id)
        return now is not None and now.status == "running" and now.claim == job.claim

    def claim(self, kind: str) -> Job | None:
        with self._lock:
            now = datetime.now(UTC)
            due = [
                j
                for j in self._jobs.values()
                if j.kind == kind
                and (
                    (j.status == "waiting" and j.run_at <= now)
                    or (
                        j.status == "running"
                        and j.lease_until is not None
                        and j.lease_until < now
                        and j.attempts < max_attempts(j)
                    )
                )
            ]
            if not due:
                return None
            job = min(due, key=lambda j: (j.run_at, j.id))
            return self._set(job, status="running", attempts=job.attempts + 1,
                             claim=uuid.uuid4(), lease_until=now + LEASE)  # fmt: skip

    def fail_abandoned(self, kind: str) -> list[Job]:
        with self._lock:
            now = datetime.now(UTC)
            return [
                self._set(j, status="failed", error="the worker stopped", finished_at=now)
                for j in list(self._jobs.values())
                if j.kind == kind and j.status == "running" and j.attempts >= max_attempts(j)
                and j.lease_until is not None and j.lease_until < now
            ]  # fmt: skip

    def renew(self, job: Job) -> bool:
        with self._lock:
            if not self._held(job):
                return False
            self._set(job, lease_until=datetime.now(UTC) + LEASE)
            return True

    def save_result(self, job: Job, result: dict[str, Any]) -> bool:
        with self._lock:
            if not self._held(job):
                return False
            self._set(job, result=result)
            return True

    def complete(self, job: Job) -> bool:
        with self._lock:
            if not self._held(job):
                return False
            self._set(job, status="done", error=None, finished_at=datetime.now(UTC))
            return True

    def retry_or_fail(self, job: Job, error: str, retry_in: timedelta | None) -> Job | None:
        with self._lock:
            if not self._held(job):
                return None
            now = datetime.now(UTC)
            if retry_in is None:
                return self._set(job, status="failed", error=error, finished_at=now)
            if job.dedupe_key and any(
                j.dedupe_key == job.dedupe_key and j.status == "waiting"
                for j in self._jobs.values()
            ):
                return self._set(job, status="failed", error=REPLACED, finished_at=now)
            return self._set(job, status="waiting", error=error, run_at=now + retry_in)

    def get(self, job_id: int) -> Job | None:
        with self._lock:
            return self._jobs.get(job_id)

    def active(self, kind: str) -> Job | None:
        with self._lock:
            return next(
                (j for j in self._jobs.values() if j.kind == kind and j.status == "running"), None
            )

    def latest(self, kind: str) -> Job | None:
        with self._lock:
            return max(
                (j for j in self._jobs.values() if j.kind == kind),
                key=lambda j: j.id,
                default=None,
            )

    def overdue(self, kind: str, by: timedelta) -> bool:
        limit = datetime.now(UTC) - by
        with self._lock:
            return any(
                (j.status == "waiting" and j.run_at < limit)
                or (j.status == "running" and j.lease_until is not None and j.lease_until < limit)
                for j in self._jobs.values()
                if j.kind == kind
            )


# Still ours? Every write by a worker checks this, so a lost claim can't overwrite anything.
_HELD = "WHERE id = %(id)s AND claim = %(claim)s AND status = 'running'"


class PostgresJobQueue:
    """All times come from the database's clock, so workers on other machines agree."""

    def __init__(self, url: str) -> None:
        self.url = url  # schema is created by PostgresReadingLog.init_schema

    def enqueue(
        self,
        kind: str,
        payload: dict[str, Any] | None = None,
        *,
        dedupe_key: str | None = None,
        delay: timedelta = timedelta(0),
        min_gap: timedelta = timedelta(0),
        conn: psycopg.Connection[Any] | None = None,
    ) -> Job:
        with nullcontext(conn) if conn else connect(self.url) as c:
            row = (
                c.cursor(row_factory=dict_row)
                .execute(
                    """
                    INSERT INTO jobs (kind, payload, dedupe_key, trace, run_at)
                    VALUES (%(kind)s, %(payload)s, %(key)s, %(trace)s, GREATEST(
                        now() + %(delay)s,
                        (SELECT max(finished_at) FROM jobs
                         WHERE kind = %(kind)s AND status = 'done') + %(gap)s))
                    ON CONFLICT (dedupe_key) WHERE status = 'waiting' DO UPDATE SET
                        run_at = LEAST(jobs.run_at, EXCLUDED.run_at),
                        attempts = 0, result = NULL, error = NULL
                    RETURNING *
                    """,
                    {"kind": kind, "payload": Jsonb(payload or {}), "key": dedupe_key,
                     "trace": tracing.current(), "delay": delay, "gap": min_gap},
                )
                .fetchone()
            )  # fmt: skip
        assert row is not None
        return Job(**row)

    def claim(self, kind: str) -> Job | None:
        with connect(self.url) as conn, conn.cursor(row_factory=dict_row) as cur:
            row = cur.execute(
                """
                UPDATE jobs SET status = 'running', attempts = attempts + 1,
                    claim = gen_random_uuid(), lease_until = now() + %(lease)s
                WHERE id = (
                    SELECT id FROM jobs
                    WHERE kind = %(kind)s AND (
                        (status = 'waiting' AND run_at <= now())
                        OR (status = 'running' AND lease_until < now() AND attempts <
                            CASE WHEN result IS NULL THEN %(max)s ELSE %(max_result)s END))
                    ORDER BY run_at, id
                    LIMIT 1
                    FOR UPDATE SKIP LOCKED)
                RETURNING *
                """,
                {
                    "kind": kind,
                    "lease": LEASE,
                    "max": MAX_ATTEMPTS[kind],
                    "max_result": MAX_ATTEMPTS_WITH_RESULT,
                },
            ).fetchone()
        return Job(**row) if row else None

    def fail_abandoned(self, kind: str) -> list[Job]:
        with connect(self.url) as conn, conn.cursor(row_factory=dict_row) as cur:
            rows = cur.execute(
                """
                UPDATE jobs SET status = 'failed', error = 'the worker stopped',
                    finished_at = now()
                WHERE kind = %s AND status = 'running' AND lease_until < now()
                    AND attempts >= CASE WHEN result IS NULL THEN %s ELSE %s END
                RETURNING *
                """,
                (kind, MAX_ATTEMPTS[kind], MAX_ATTEMPTS_WITH_RESULT),
            ).fetchall()
        return [Job(**r) for r in rows]

    def renew(self, job: Job) -> bool:
        with connect(self.url) as conn:
            cur = conn.execute(
                "UPDATE jobs SET lease_until = now() + %(lease)s " + _HELD,
                {"lease": LEASE, "id": job.id, "claim": job.claim},
            )
            return cur.rowcount == 1

    def save_result(self, job: Job, result: dict[str, Any]) -> bool:
        with connect(self.url) as conn:
            cur = conn.execute(
                "UPDATE jobs SET result = %(result)s " + _HELD,
                {"result": Jsonb(result), "id": job.id, "claim": job.claim},
            )
            return cur.rowcount == 1

    def complete(self, job: Job) -> bool:
        with connect(self.url) as conn:
            cur = conn.execute(
                "UPDATE jobs SET status = 'done', error = NULL, finished_at = now() " + _HELD,
                {"id": job.id, "claim": job.claim},
            )
            return cur.rowcount == 1

    def retry_or_fail(self, job: Job, error: str, retry_in: timedelta | None) -> Job | None:
        if retry_in is None:
            return self._fail(job, error)
        try:
            with connect(self.url) as conn, conn.cursor(row_factory=dict_row) as cur:
                row = cur.execute(
                    "UPDATE jobs SET status = 'waiting', error = %(error)s, "
                    "run_at = now() + %(retry_in)s " + _HELD + " RETURNING *",
                    {"error": error, "retry_in": retry_in, "id": job.id, "claim": job.claim},
                ).fetchone()
        except psycopg.errors.UniqueViolation:  # a newer one is already waiting
            return self._fail(job, REPLACED)
        return Job(**row) if row else None

    def _fail(self, job: Job, error: str) -> Job | None:
        with connect(self.url) as conn, conn.cursor(row_factory=dict_row) as cur:
            row = cur.execute(
                "UPDATE jobs SET status = 'failed', error = %(error)s, finished_at = now() "
                + _HELD
                + " RETURNING *",
                {"error": error, "id": job.id, "claim": job.claim},
            ).fetchone()
        return Job(**row) if row else None

    def get(self, job_id: int) -> Job | None:
        with connect(self.url) as conn, conn.cursor(row_factory=dict_row) as cur:
            row = cur.execute("SELECT * FROM jobs WHERE id = %s", (job_id,)).fetchone()
        return Job(**row) if row else None

    def active(self, kind: str) -> Job | None:
        with connect(self.url) as conn, conn.cursor(row_factory=dict_row) as cur:
            row = cur.execute(
                "SELECT * FROM jobs WHERE kind = %s AND status = 'running' ORDER BY id LIMIT 1",
                (kind,),
            ).fetchone()
        return Job(**row) if row else None

    def latest(self, kind: str) -> Job | None:
        with connect(self.url) as conn, conn.cursor(row_factory=dict_row) as cur:
            row = cur.execute(
                "SELECT * FROM jobs WHERE kind = %s ORDER BY id DESC LIMIT 1", (kind,)
            ).fetchone()
        return Job(**row) if row else None

    def overdue(self, kind: str, by: timedelta) -> bool:
        with connect(self.url) as conn:
            row = conn.execute(
                """
                SELECT EXISTS (SELECT 1 FROM jobs
                    WHERE kind = %s AND (
                        (status = 'waiting' AND run_at < now() - %s)
                        OR (status = 'running' AND lease_until < now() - %s)))
                """,
                (kind, by, by),
            ).fetchone()
        return bool(row and row[0])


JOBS_LOGIN = "bookfinder_jobs"


def create_jobs_login(url: str, password: str) -> None:
    """A database login for the workers: it can add, take and update jobs, and nothing else.

    Runs at every start, so changing the password in .env is enough to change it here.
    """
    login = sql.Identifier(JOBS_LOGIN)
    with psycopg.connect(url) as conn:
        exists = conn.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", (JOBS_LOGIN,)).fetchone()
        verb = sql.SQL("ALTER" if exists else "CREATE")
        conn.execute(
            sql.SQL("{} ROLE {} LOGIN PASSWORD {}").format(verb, login, sql.Literal(password))
        )
        conn.execute(sql.SQL("GRANT SELECT, INSERT, UPDATE ON jobs TO {}").format(login))
        conn.execute(sql.SQL("GRANT USAGE ON SEQUENCE jobs_id_seq TO {}").format(login))
