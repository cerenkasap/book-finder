"""The recommender's latest picks. Each run replaces the previous list."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Protocol

import psycopg
from psycopg.rows import dict_row
from pydantic import BaseModel

from bookfinder.recommender import Pick


class SavedPicks(BaseModel):
    run_at: datetime
    picks: list[Pick]


class PickStore(Protocol):
    def replace(self, picks: list[Pick]) -> SavedPicks: ...
    def latest(self) -> SavedPicks | None: ...


class InMemoryPickStore:
    def __init__(self) -> None:
        self._saved: SavedPicks | None = None

    def replace(self, picks: list[Pick]) -> SavedPicks:
        self._saved = SavedPicks(run_at=datetime.now(UTC), picks=list(picks))
        return self._saved

    def latest(self) -> SavedPicks | None:
        return self._saved


class PostgresPickStore:
    def __init__(self, url: str) -> None:
        self.url = url  # schema is created by PostgresReadingLog.init_schema

    def replace(self, picks: list[Pick]) -> SavedPicks:
        run_at = datetime.now(UTC)
        with psycopg.connect(self.url) as conn, conn.transaction():
            conn.execute("DELETE FROM picks")
            for i, p in enumerate(picks):
                conn.execute(
                    """
                    INSERT INTO picks (run_at, position, title, author, reason, suggested_by)
                    VALUES (%s, %s, %s, %s, %s, %s)
                    """,
                    (run_at, i, p.title, p.author, p.reason, p.suggested_by),
                )
        return SavedPicks(run_at=run_at, picks=list(picks))

    def latest(self) -> SavedPicks | None:
        with psycopg.connect(self.url) as conn, conn.cursor(row_factory=dict_row) as cur:
            rows = cur.execute("SELECT * FROM picks ORDER BY position").fetchall()
        if not rows:
            return None
        return SavedPicks(
            run_at=rows[0]["run_at"],
            picks=[
                Pick(title=r["title"], author=r["author"], reason=r["reason"],
                     suggested_by=r["suggested_by"])
                for r in rows
            ],
        )  # fmt: skip
