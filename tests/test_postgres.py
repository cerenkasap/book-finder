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
