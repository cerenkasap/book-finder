"""Reading log: the books you have finished.

Two stores behind one small interface:
- PostgresReadingLog: the real one (local Docker Postgres or Neon in the cloud).
- InMemoryReadingLog: used in tests and when no database URL is set,
  so the API still runs with zero setup.

Two ways a book gets in:
- add(): the form or POST /finished. Dedupe on (title, author, finished_on).
- upsert_synced(): Hardcover sync. Keyed on Hardcover's user_book id, so a later
  change in the app (new rating, corrected date) updates the row instead of duplicating it.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any, Literal, LiteralString, Protocol, cast

import psycopg
import psycopg.errors
from psycopg.rows import dict_row
from pydantic import BaseModel, Field

Source = Literal["api", "form", "hardcover"]

# Called for each new book, inside the same transaction (None in memory). If it fails, the
# book isn't saved either, so a book can never be logged without its job.
OnNewBook = Callable[[psycopg.Connection[Any] | None], object]

SCHEMA_PATH = Path(__file__).with_name("schema.sql")


class FinishedBookIn(BaseModel):
    title: str = Field(min_length=1, max_length=300)
    author: str = Field(min_length=1, max_length=200)
    finished_on: date = Field(default_factory=date.today)
    rating: int | None = Field(default=None, ge=1, le=5)
    notes: str | None = Field(default=None, max_length=2000)
    isbn: str | None = Field(default=None, max_length=20)
    source: Source = "api"
    # Filled by the Hardcover sync. The description feeds recommendations in step 2.
    hardcover_id: int | None = None
    description: str | None = None
    cover_url: str | None = Field(default=None, max_length=1000)
    genres: list[str] = Field(default_factory=list, max_length=5)


class FinishedBook(FinishedBookIn):
    id: int
    created_at: datetime
    # Main colour of the cover, for the public shelf's spines. None = not checked yet,
    # "" = checked but no usable cover.
    spine_color: str | None = None


def dedupe_key(book: FinishedBookIn) -> tuple[str, str, date]:
    return (book.title.strip().lower(), book.author.strip().lower(), book.finished_on)


class ReadingLog(Protocol):
    def add(self, book: FinishedBookIn) -> tuple[FinishedBook, bool]:
        """Store a book. Returns (row, created). created is False for a duplicate."""
        ...

    def upsert_synced(self, book: FinishedBookIn) -> bool:
        """Insert or update by hardcover_id. Returns True if the row is new."""
        ...

    def recent(self, limit: int = 50) -> list[FinishedBook]:
        """Most recently finished first."""
        ...

    def get_cursor(self, source: str) -> datetime | None:
        """Where the last sync for this source stopped (max updated_at seen)."""
        ...

    def set_cursor(self, source: str, value: datetime) -> None: ...

    def missing_spine_colors(self, limit: int) -> list[FinishedBook]:
        """Books with a cover whose colour hasn't been worked out yet."""
        ...

    def set_spine_color(self, book_id: int, color: str) -> None: ...


class InMemoryReadingLog:
    def __init__(self, on_new_book: OnNewBook | None = None) -> None:
        self.on_new_book = on_new_book
        self._rows: dict[tuple[str, str, date], FinishedBook] = {}
        self._by_hardcover: dict[int, tuple[str, str, date]] = {}
        self._cursors: dict[str, datetime] = {}

    def add(self, book: FinishedBookIn) -> tuple[FinishedBook, bool]:
        key = dedupe_key(book)
        if key in self._rows:
            return self._rows[key], False
        row = FinishedBook(
            id=len(self._rows) + 1, created_at=datetime.now(UTC), **book.model_dump()
        )
        self._rows[key] = row
        if book.hardcover_id is not None:
            self._by_hardcover[book.hardcover_id] = key
        if self.on_new_book:
            self.on_new_book(None)
        return row, True

    def upsert_synced(self, book: FinishedBookIn) -> bool:
        assert book.hardcover_id is not None
        # Already synced before, or logged by hand earlier: update that row in place.
        old_key = self._by_hardcover.get(book.hardcover_id) or dedupe_key(book)
        if old_key not in self._rows:
            return self.add(book)[1]
        old = self._rows.pop(old_key)
        new_key = dedupe_key(book)
        self._rows[new_key] = FinishedBook(
            id=old.id,
            created_at=old.created_at,
            spine_color=old.spine_color if book.cover_url == old.cover_url else None,
            **book.model_dump(),
        )
        self._by_hardcover[book.hardcover_id] = new_key
        return False

    def recent(self, limit: int = 50) -> list[FinishedBook]:
        rows = sorted(self._rows.values(), key=lambda r: (r.finished_on, r.id), reverse=True)
        return rows[:limit]

    def get_cursor(self, source: str) -> datetime | None:
        return self._cursors.get(source)

    def set_cursor(self, source: str, value: datetime) -> None:
        self._cursors[source] = value

    def missing_spine_colors(self, limit: int) -> list[FinishedBook]:
        todo = [r for r in self._rows.values() if r.spine_color is None and (r.cover_url or r.isbn)]
        return todo[:limit]

    def set_spine_color(self, book_id: int, color: str) -> None:
        for key, row in self._rows.items():  # O(n), fine for an in-memory dev store
            if row.id == book_id:
                self._rows[key] = row.model_copy(update={"spine_color": color})
                return


INSERT_COLUMNS = (
    "(title, author, finished_on, rating, notes, isbn, source, hardcover_id, description, "
    "cover_url, genres) VALUES (%(title)s, %(author)s, %(finished_on)s, %(rating)s, "
    "%(notes)s, %(isbn)s, %(source)s, %(hardcover_id)s, %(description)s, %(cover_url)s, "
    "%(genres)s)"
)


class PostgresReadingLog:
    """One short-lived connection per call. Fine for a personal app; swap in a
    psycopg_pool.ConnectionPool if traffic ever grows."""

    def __init__(self, url: str, on_new_book: OnNewBook | None = None) -> None:
        self.url = url
        self.on_new_book = on_new_book

    def init_schema(self) -> None:
        with psycopg.connect(self.url) as conn:
            # Trusted file shipped with the code, so the LiteralString cast is safe.
            conn.execute(cast(LiteralString, SCHEMA_PATH.read_text()))  # idempotent

    def add(self, book: FinishedBookIn) -> tuple[FinishedBook, bool]:
        with psycopg.connect(self.url) as conn, conn.cursor(row_factory=dict_row) as cur:
            row = cur.execute(
                "INSERT INTO finished_books "
                + INSERT_COLUMNS
                + " ON CONFLICT DO NOTHING RETURNING *",
                book.model_dump(),
            ).fetchone()
            if row is not None:
                if self.on_new_book:
                    self.on_new_book(conn)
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

    def upsert_synced(self, book: FinishedBookIn) -> bool:
        assert book.hardcover_id is not None
        try:
            return self._upsert_by_hardcover_id(book)
        except psycopg.errors.UniqueViolation:
            # Same book was logged by hand (form/API) before: adopt that row.
            self._link_manual_row(book)
            return False

    def _upsert_by_hardcover_id(self, book: FinishedBookIn) -> bool:
        with psycopg.connect(self.url) as conn:
            row = conn.execute(
                "INSERT INTO finished_books "
                + INSERT_COLUMNS
                + """
                ON CONFLICT (hardcover_id) DO UPDATE SET
                    title = EXCLUDED.title, author = EXCLUDED.author,
                    finished_on = EXCLUDED.finished_on, rating = EXCLUDED.rating,
                    notes = EXCLUDED.notes, isbn = EXCLUDED.isbn,
                    description = EXCLUDED.description, cover_url = EXCLUDED.cover_url,
                    spine_color = CASE WHEN finished_books.cover_url IS DISTINCT FROM
                        EXCLUDED.cover_url THEN NULL ELSE finished_books.spine_color END,
                    genres = EXCLUDED.genres
                RETURNING (xmax = 0) AS inserted
                """,
                book.model_dump(),
            ).fetchone()
            # xmax = 0 only for a freshly inserted row: a standard Postgres upsert trick.
            created = bool(row and row[0])
            if created and self.on_new_book:
                self.on_new_book(conn)
        return created

    def _link_manual_row(self, book: FinishedBookIn) -> None:
        with psycopg.connect(self.url) as conn:
            conn.execute(
                """
                UPDATE finished_books SET
                    hardcover_id = %(hardcover_id)s, source = %(source)s,
                    rating = COALESCE(%(rating)s, rating), notes = COALESCE(%(notes)s, notes),
                    isbn = COALESCE(%(isbn)s, isbn), description = %(description)s,
                    cover_url = COALESCE(%(cover_url)s, cover_url), genres = %(genres)s
                WHERE lower(title) = lower(%(title)s) AND lower(author) = lower(%(author)s)
                  AND finished_on = %(finished_on)s
                """,
                book.model_dump(),
            )

    def recent(self, limit: int = 50) -> list[FinishedBook]:
        with psycopg.connect(self.url) as conn, conn.cursor(row_factory=dict_row) as cur:
            rows = cur.execute(
                "SELECT * FROM finished_books ORDER BY finished_on DESC, id DESC LIMIT %s",
                (limit,),
            ).fetchall()
        return [FinishedBook(**r) for r in rows]

    def get_cursor(self, source: str) -> datetime | None:
        with psycopg.connect(self.url) as conn:
            row = conn.execute(
                "SELECT cursor FROM sync_state WHERE source = %s", (source,)
            ).fetchone()
        return row[0] if row else None

    def set_cursor(self, source: str, value: datetime) -> None:
        with psycopg.connect(self.url) as conn:
            conn.execute(
                """
                INSERT INTO sync_state (source, cursor) VALUES (%s, %s)
                ON CONFLICT (source) DO UPDATE SET cursor = EXCLUDED.cursor
                """,
                (source, value),
            )

    def missing_spine_colors(self, limit: int) -> list[FinishedBook]:
        with psycopg.connect(self.url) as conn, conn.cursor(row_factory=dict_row) as cur:
            rows = cur.execute(
                """
                SELECT * FROM finished_books
                WHERE spine_color IS NULL AND (cover_url IS NOT NULL OR isbn IS NOT NULL)
                ORDER BY finished_on DESC LIMIT %s
                """,
                (limit,),
            ).fetchall()
        return [FinishedBook(**r) for r in rows]

    def set_spine_color(self, book_id: int, color: str) -> None:
        with psycopg.connect(self.url) as conn:
            conn.execute(
                "UPDATE finished_books SET spine_color = %s WHERE id = %s", (color, book_id)
            )
