"""Book suggestions from visitors of the public shelf.

Anyone can suggest; nothing shows publicly until the owner approves it.
Abuse controls (enough for a personal page, not for a big site):
- a hidden "website" field that only bots fill in (honeypot)
- a per-visitor rate limit kept in memory (resets on restart; one server, so fine)
- length limits on every field
"""

from __future__ import annotations

import time
from collections import deque
from datetime import UTC, datetime
from typing import Literal, Protocol

import psycopg
from psycopg.rows import dict_row
from pydantic import BaseModel, Field

Status = Literal["pending", "approved", "dismissed"]


class SuggestionIn(BaseModel):
    title: str = Field(min_length=1, max_length=200)
    author: str | None = Field(default=None, max_length=120)
    suggested_by: str | None = Field(default=None, max_length=60)
    message: str | None = Field(default=None, max_length=500)
    website: str | None = Field(default=None, max_length=200)  # honeypot: humans never see it


class Suggestion(BaseModel):
    id: int
    title: str
    author: str | None
    suggested_by: str | None
    message: str | None
    status: Status
    created_at: datetime


class SuggestionStore(Protocol):
    def add(self, s: SuggestionIn) -> Suggestion: ...
    def by_status(self, status: Status, limit: int = 100) -> list[Suggestion]: ...
    def set_status(self, id: int, status: Status) -> bool: ...


class InMemorySuggestionStore:
    def __init__(self) -> None:
        self._rows: dict[int, Suggestion] = {}

    def add(self, s: SuggestionIn) -> Suggestion:
        row = Suggestion(
            id=len(self._rows) + 1,
            status="pending",
            created_at=datetime.now(UTC),
            **s.model_dump(exclude={"website"}),
        )
        self._rows[row.id] = row
        return row

    def by_status(self, status: Status, limit: int = 100) -> list[Suggestion]:
        rows = [r for r in self._rows.values() if r.status == status]
        return sorted(rows, key=lambda r: r.id, reverse=True)[:limit]

    def set_status(self, id: int, status: Status) -> bool:
        if id not in self._rows:
            return False
        self._rows[id] = self._rows[id].model_copy(update={"status": status})
        return True


class PostgresSuggestionStore:
    def __init__(self, url: str) -> None:
        self.url = url  # schema is created by PostgresReadingLog.init_schema

    def add(self, s: SuggestionIn) -> Suggestion:
        with psycopg.connect(self.url) as conn, conn.cursor(row_factory=dict_row) as cur:
            row = cur.execute(
                """
                INSERT INTO suggestions (title, author, suggested_by, message)
                VALUES (%(title)s, %(author)s, %(suggested_by)s, %(message)s) RETURNING *
                """,
                s.model_dump(exclude={"website"}),
            ).fetchone()
        assert row is not None
        return Suggestion(**row)

    def by_status(self, status: Status, limit: int = 100) -> list[Suggestion]:
        with psycopg.connect(self.url) as conn, conn.cursor(row_factory=dict_row) as cur:
            rows = cur.execute(
                "SELECT * FROM suggestions WHERE status = %s ORDER BY id DESC LIMIT %s",
                (status, limit),
            ).fetchall()
        return [Suggestion(**r) for r in rows]

    def set_status(self, id: int, status: Status) -> bool:
        with psycopg.connect(self.url) as conn:
            cur = conn.execute("UPDATE suggestions SET status = %s WHERE id = %s", (status, id))
            return cur.rowcount == 1


class RateLimiter:
    """Sliding window per key: at most `limit` hits per `window` seconds.

    deque per key: O(1) append/popleft. Memory is bounded by active visitors.
    """

    def __init__(self, limit: int, window: float) -> None:
        self.limit, self.window = limit, window
        self._hits: dict[str, deque[float]] = {}

    def allow(self, key: str, now: float | None = None) -> bool:
        now = time.monotonic() if now is None else now
        hits = self._hits.setdefault(key, deque())
        while hits and now - hits[0] > self.window:
            hits.popleft()
        if len(hits) >= self.limit:
            return False
        hits.append(now)
        return True
