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

from bookfinder.storage.job_queue import AlsoDo

Status = Literal["pending", "approved", "dismissed"]


class SuggestionIn(BaseModel):
    title: str = Field(min_length=1, max_length=200)
    author: str | None = Field(default=None, max_length=120)
    suggested_by: str | None = Field(default=None, max_length=60)
    message: str | None = Field(default=None, max_length=500)
    website: str | None = Field(default=None, max_length=200)  # honeypot: humans never see it


class BookDetails(BaseModel):
    """What the shelf shows about a suggested book, looked up in the Hardcover catalog."""

    description: str | None = None
    genres: list[str] = []
    isbn: str | None = None
    spine_color: str | None = None


class Suggestion(BaseModel):
    id: int
    title: str
    author: str | None
    suggested_by: str | None
    message: str | None
    status: Status
    created_at: datetime
    description: str | None = None
    genres: list[str] = []
    isbn: str | None = None
    spine_color: str | None = None
    details_checked: bool = False  # True once looked up, even if nothing was found


class SuggestionStore(Protocol):
    def add(self, s: SuggestionIn, also: AlsoDo | None = None) -> Suggestion:
        """also: runs in the same transaction."""
        ...

    def by_status(self, status: Status, limit: int = 100) -> list[Suggestion]: ...
    def set_status(self, id: int, status: Status) -> bool: ...
    def missing_details(self, limit: int = 20) -> list[Suggestion]: ...
    def set_details(self, id: int, details: BookDetails) -> None: ...


class InMemorySuggestionStore:
    def __init__(self) -> None:
        self._rows: dict[int, Suggestion] = {}

    def add(self, s: SuggestionIn, also: AlsoDo | None = None) -> Suggestion:
        row = Suggestion(
            id=len(self._rows) + 1,
            status="pending",
            created_at=datetime.now(UTC),
            **s.model_dump(exclude={"website"}),
        )
        self._rows[row.id] = row
        if also:
            also(None)
        return row

    def by_status(self, status: Status, limit: int = 100) -> list[Suggestion]:
        rows = [r for r in self._rows.values() if r.status == status]
        return sorted(rows, key=lambda r: r.id, reverse=True)[:limit]

    def set_status(self, id: int, status: Status) -> bool:
        if id not in self._rows:
            return False
        self._rows[id] = self._rows[id].model_copy(update={"status": status})
        return True

    def missing_details(self, limit: int = 20) -> list[Suggestion]:
        rows = [r for r in self._rows.values() if not r.details_checked and r.status != "dismissed"]
        return rows[:limit]

    def set_details(self, id: int, details: BookDetails) -> None:
        if id in self._rows:
            update = details.model_dump() | {"details_checked": True}
            self._rows[id] = self._rows[id].model_copy(update=update)


class PostgresSuggestionStore:
    def __init__(self, url: str) -> None:
        self.url = url  # schema is created by PostgresReadingLog.init_schema

    def add(self, s: SuggestionIn, also: AlsoDo | None = None) -> Suggestion:
        with psycopg.connect(self.url) as conn, conn.cursor(row_factory=dict_row) as cur:
            row = cur.execute(
                """
                INSERT INTO suggestions (title, author, suggested_by, message)
                VALUES (%(title)s, %(author)s, %(suggested_by)s, %(message)s) RETURNING *
                """,
                s.model_dump(exclude={"website"}),
            ).fetchone()
            if also:
                also(conn)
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

    def missing_details(self, limit: int = 20) -> list[Suggestion]:
        with psycopg.connect(self.url) as conn, conn.cursor(row_factory=dict_row) as cur:
            rows = cur.execute(
                """
                SELECT * FROM suggestions
                WHERE NOT details_checked AND status <> 'dismissed'
                ORDER BY status = 'approved' DESC, id LIMIT %s
                """,
                (limit,),
            ).fetchall()
        return [Suggestion(**r) for r in rows]

    def set_details(self, id: int, details: BookDetails) -> None:
        with psycopg.connect(self.url) as conn:
            conn.execute(
                """
                UPDATE suggestions SET description = %(description)s, genres = %(genres)s,
                    isbn = %(isbn)s, spine_color = %(spine_color)s, details_checked = true
                WHERE id = %(id)s
                """,
                details.model_dump() | {"id": id},
            )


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
