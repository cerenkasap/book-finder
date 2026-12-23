"""The recommender's latest picks. Each run replaces the previous list."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Protocol

import psycopg
from psycopg.rows import dict_row
from pydantic import BaseModel

from bookfinder.agent.recommender import Pick, RunResult
from bookfinder.storage.job_queue import AlsoDo


class SavedPicks(BaseModel):
    run_at: datetime
    picks: list[Pick]
    run: RunResult | None = None  # how the agent got there: steps, tokens, time


class PickStore(Protocol):
    def replace(
        self,
        picks: list[Pick],
        run: RunResult | None = None,
        *,
        job_id: int | None = None,
        also: AlsoDo | None = None,
    ) -> SavedPicks:
        """Swap in a new list. Repeating it with the same job_id changes nothing.

        also: runs in the same transaction, only when the list really is new."""
        ...

    def latest(self) -> SavedPicks | None: ...


class InMemoryPickStore:
    def __init__(self) -> None:
        self._saved: SavedPicks | None = None
        self._job_id: int | None = None

    def replace(
        self,
        picks: list[Pick],
        run: RunResult | None = None,
        *,
        job_id: int | None = None,
        also: AlsoDo | None = None,
    ) -> SavedPicks:
        if self._saved and job_id is not None and job_id == self._job_id:
            return self._saved
        self._job_id = job_id
        if also:
            also(None)
        self._saved = SavedPicks(run_at=datetime.now(UTC), picks=list(picks), run=run)
        return self._saved

    def latest(self) -> SavedPicks | None:
        return self._saved


class PostgresPickStore:
    def __init__(self, url: str) -> None:
        self.url = url  # schema is created by PostgresReadingLog.init_schema

    def replace(
        self,
        picks: list[Pick],
        run: RunResult | None = None,
        *,
        job_id: int | None = None,
        also: AlsoDo | None = None,
    ) -> SavedPicks:
        run_at = datetime.now(UTC)
        with psycopg.connect(self.url) as conn, conn.transaction():
            if job_id is not None:
                # Already delivered (the worker crashed before marking the job done). Keep
                # the first run_at: my votes are tied to it.
                done = conn.execute(
                    "SELECT run_at FROM pick_runs WHERE job_id = %s", (job_id,)
                ).fetchone()
                if done:
                    return SavedPicks(run_at=done[0], picks=list(picks), run=run)
            conn.execute("DELETE FROM picks")
            conn.execute("DELETE FROM pick_runs")
            if run is not None:
                conn.execute(
                    "INSERT INTO pick_runs (run_at, result, job_id) VALUES (%s, %s, %s)",
                    (run_at, run.model_dump_json(exclude={"picks"}), job_id),
                )
            for i, p in enumerate(picks):
                conn.execute(
                    """
                    INSERT INTO picks (run_at, position, title, author, reason, suggested_by)
                    VALUES (%s, %s, %s, %s, %s, %s)
                    """,
                    (run_at, i, p.title, p.author, p.reason, None),  # column kept for old rows
                )
            if also:
                also(conn)
        return SavedPicks(run_at=run_at, picks=list(picks), run=run)

    def latest(self) -> SavedPicks | None:
        with psycopg.connect(self.url) as conn, conn.cursor(row_factory=dict_row) as cur:
            rows = cur.execute("SELECT * FROM picks ORDER BY position").fetchall()
            trace = cur.execute("SELECT result FROM pick_runs LIMIT 1").fetchone()
        if not rows:
            return None
        return SavedPicks(
            run_at=rows[0]["run_at"],
            picks=[
                Pick(title=r["title"], author=r["author"], reason=r["reason"])
                for r in rows
            ],
            run=RunResult.model_validate(trace["result"] | {"picks": []}) if trace else None,
        )  # fmt: skip
