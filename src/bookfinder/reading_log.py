"""Reading log: the books you have finished.

Two stores behind one small interface:
- PostgresReadingLog: the real one (local Docker Postgres or Neon in the cloud).
- InMemoryReadingLog: used in tests and when no database URL is set,
  so the API still runs with zero setup.

Dedupe rule: the same (title, author, finished_on) is stored once, so re-running
a CSV import is safe. Postgres enforces it with a unique index; the in-memory
store uses a dict keyed the same way (O(1) duplicate check).
"""

from __future__ import annotations

from datetime import date, datetime
from pathlib import Path
from typing import Literal, LiteralString, Protocol, cast

import psycopg
from psycopg.rows import dict_row
from pydantic import BaseModel, Field

Source = Literal["api", "form", "goodreads", "storygraph"]

SCHEMA_PATH = Path(__file__).with_name("schema.sql")


class FinishedBookIn(BaseModel):
    title: str = Field(min_length=1, max_length=300)
    author: str = Field(min_length=1, max_length=200)
    finished_on: date = Field(default_factory=date.today)
    rating: int | None = Field(default=None, ge=1, le=5)
    notes: str | None = Field(default=None, max_length=2000)
    isbn: str | None = Field(default=None, max_length=20)
    source: Source = "api"


class FinishedBook(FinishedBookIn):
    id: int
    created_at: datetime


def dedupe_key(book: FinishedBookIn) -> tuple[str, str, date]:
    return (book.title.strip().lower(), book.author.strip().lower(), book.finished_on)


class ReadingLog(Protocol):
    def add(self, book: FinishedBookIn) -> tuple[FinishedBook, bool]:
        """Store a book. Returns (row, created). created is False for a duplicate."""
        ...

    def recent(self, limit: int = 50) -> list[FinishedBook]:
        """Most recently finished first."""
        ...


class InMemoryReadingLog:
    def __init__(self) -> None:
        self._rows: dict[tuple[str, str, date], FinishedBook] = {}

    def add(self, book: FinishedBookIn) -> tuple[FinishedBook, bool]:
        key = dedupe_key(book)
        if key in self._rows:
            return self._rows[key], False
        row = FinishedBook(id=len(self._rows) + 1, created_at=datetime.now(), **book.model_dump())
        self._rows[key] = row
        return row, True

    def recent(self, limit: int = 50) -> list[FinishedBook]:
        rows = sorted(self._rows.values(), key=lambda r: (r.finished_on, r.id), reverse=True)
        return rows[:limit]


class PostgresReadingLog:
    """One short-lived connection per call. Fine for a personal app; swap in a
    psycopg_pool.ConnectionPool if traffic ever grows."""

    def __init__(self, url: str) -> None:
        self.url = url

    def init_schema(self) -> None:
        with psycopg.connect(self.url) as conn:
            # Trusted file shipped with the code, so the LiteralString cast is safe.
            conn.execute(cast(LiteralString, SCHEMA_PATH.read_text()))  # idempotent

    def add(self, book: FinishedBookIn) -> tuple[FinishedBook, bool]:
        with psycopg.connect(self.url) as conn, conn.cursor(row_factory=dict_row) as cur:
            row = cur.execute(
                """
                INSERT INTO finished_books
                    (title, author, finished_on, rating, notes, isbn, source)
                VALUES (%(title)s, %(author)s, %(finished_on)s, %(rating)s,
                        %(notes)s, %(isbn)s, %(source)s)
                ON CONFLICT DO NOTHING
                RETURNING *
                """,
                book.model_dump(),
            ).fetchone()
            if row is not None:
                return FinishedBook(**row), True
            existing = cur.execute(
                """
                SELECT * FROM finished_books
                WHERE lower(title) = %s AND lower(author) = %s AND finished_on = %s
                """,
                dedupe_key(book),
            ).fetchone()
            assert existing is not None
            return FinishedBook(**existing), False

    def recent(self, limit: int = 50) -> list[FinishedBook]:
        with psycopg.connect(self.url) as conn, conn.cursor(row_factory=dict_row) as cur:
            rows = cur.execute(
                "SELECT * FROM finished_books ORDER BY finished_on DESC, id DESC LIMIT %s",
                (limit,),
            ).fetchall()
        return [FinishedBook(**r) for r in rows]
