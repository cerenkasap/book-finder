"""Runs against a real Postgres when BOOKFINDER_TEST_DATABASE_URL is set (CI does this)."""

import os
from datetime import date

import psycopg
import pytest

from bookfinder.reading_log import FinishedBookIn, PostgresReadingLog

URL = os.environ.get("BOOKFINDER_TEST_DATABASE_URL")
pytestmark = pytest.mark.skipif(URL is None, reason="BOOKFINDER_TEST_DATABASE_URL not set")


@pytest.fixture
def log() -> PostgresReadingLog:
    assert URL is not None
    store = PostgresReadingLog(URL)
    store.init_schema()
    store.init_schema()  # idempotent
    with psycopg.connect(URL) as conn:
        conn.execute("TRUNCATE finished_books RESTART IDENTITY")
    return store


def test_add_list_and_dedupe(log: PostgresReadingLog) -> None:
    book = FinishedBookIn(title="Stoner", author="John Williams", finished_on=date(2024, 3, 10))
    row, created = log.add(book)
    assert created and row.id == 1
    dup, created_again = log.add(book.model_copy(update={"title": "STONER"}))
    assert not created_again and dup.id == 1
    later = FinishedBookIn(title="Piranesi", author="Susanna Clarke", finished_on=date(2024, 5, 1))
    log.add(later)
    assert [b.title for b in log.recent()] == ["Piranesi", "Stoner"]


def test_upsert_synced(log: PostgresReadingLog) -> None:
    book = FinishedBookIn(
        title="Klara and the Sun",
        author="Kazuo Ishiguro",
        finished_on=date(2026, 12, 10),
        rating=4,
        source="hardcover",
        hardcover_id=7,
        description="An Artificial Friend.",
        cover_url="https://assets.hardcover.app/klara.jpg",
    )
    assert log.upsert_synced(book) is True
    assert log.upsert_synced(book.model_copy(update={"rating": 2})) is False
    [row] = log.recent()
    assert row.rating == 2 and row.hardcover_id == 7
    assert row.cover_url == "https://assets.hardcover.app/klara.jpg"


def test_upsert_adopts_manual_row(log: PostgresReadingLog) -> None:
    manual = FinishedBookIn(title="Stoner", author="John Williams", finished_on=date(2024, 3, 10))
    log.add(manual)
    synced = manual.model_copy(update={"source": "hardcover", "hardcover_id": 9, "rating": 5})
    assert log.upsert_synced(synced) is False
    [row] = log.recent()
    assert row.hardcover_id == 9 and row.rating == 5 and row.source == "hardcover"


def test_cursor_roundtrip(log: PostgresReadingLog) -> None:
    from datetime import UTC, datetime

    with psycopg.connect(URL or "") as conn:
        conn.execute("TRUNCATE sync_state")
    assert log.get_cursor("hardcover") is None
    t = datetime(2026, 12, 10, 12, 0, tzinfo=UTC)
    log.set_cursor("hardcover", t)
    log.set_cursor("hardcover", t)
    assert log.get_cursor("hardcover") == t
