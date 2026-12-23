"""Runs against a real Postgres when BOOKFINDER_TEST_DATABASE_URL is set (CI does this)."""

import os
from datetime import date

import psycopg
import pytest

from bookfinder.storage.reading_log import FinishedBookIn, PostgresReadingLog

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


def test_spine_color_kept_until_cover_changes(log: PostgresReadingLog) -> None:
    book = FinishedBookIn(
        title="Dune",
        author="Frank Herbert",
        finished_on=date(2026, 1, 2),
        source="hardcover",
        hardcover_id=11,
        cover_url="https://img.test/a.jpg",
    )
    log.upsert_synced(book)
    [todo] = log.missing_spine_colors(10)
    log.set_spine_color(todo.id, "#c87828")
    assert log.missing_spine_colors(10) == []
    log.upsert_synced(book.model_copy(update={"rating": 4}))
    assert log.recent()[0].spine_color == "#c87828"  # same cover: keep it
    log.upsert_synced(book.model_copy(update={"cover_url": "https://img.test/b.jpg"}))
    assert log.recent()[0].spine_color is None  # new cover: work it out again


def test_pick_store_replaces_the_list(log: PostgresReadingLog) -> None:
    from bookfinder.agent.recommender import Pick, RunResult, Step
    from bookfinder.storage.picks import PostgresPickStore

    store = PostgresPickStore(URL or "")
    store.replace([Pick(title="Old", author="A", reason="r")])
    run = RunResult(
        picks=[],
        dropped_already_read=["Piranesi"],
        tool_calls=1,
        input_tokens=9,
        output_tokens=3,
        model="m",
        seconds=1.5,
        steps=[Step(tool="search_catalog", asked="sand", found="1 found: Dune")],
    )
    store.replace(
        [Pick(title="Dune", author="Frank Herbert", reason="sand"),
         Pick(title="Circe", author="Madeline Miller", reason="myth")],
        run,
    )  # fmt: skip
    saved = store.latest()
    assert saved is not None
    assert [p.title for p in saved.picks] == ["Dune", "Circe"]
    assert saved.run is not None and saved.run.steps == run.steps
    assert saved.run.dropped_already_read == ["Piranesi"]


def test_suggestion_details_roundtrip(log: PostgresReadingLog) -> None:
    from bookfinder.storage.suggestions import BookDetails, PostgresSuggestionStore, SuggestionIn

    store = PostgresSuggestionStore(URL or "")
    row = store.add(SuggestionIn(title="Babel", author="R. F. Kuang"))
    assert row.id in {r.id for r in store.missing_details(100)}
    store.set_details(
        row.id, BookDetails(description="Oxford", genres=["Fantasy"], spine_color="#b41e1e")
    )
    store.set_status(row.id, "approved")
    [saved] = [r for r in store.by_status("approved") if r.id == row.id]
    assert (saved.description, saved.genres, saved.spine_color) == (
        "Oxford",
        ["Fantasy"],
        "#b41e1e",
    )
    assert saved.details_checked and row.id not in {r.id for r in store.missing_details(100)}


def test_pick_feedback_roundtrip(log: PostgresReadingLog) -> None:
    from datetime import UTC, datetime

    from bookfinder.storage.feedback import FeedbackSummary, PostgresFeedbackStore

    with psycopg.connect(URL or "") as conn:
        conn.execute("TRUNCATE pick_feedback")
    store = PostgresFeedbackStore(URL or "")
    run1 = datetime(2026, 12, 1, tzinfo=UTC)
    run2 = datetime(2026, 12, 8, tzinfo=UTC)
    store.set_vote(run1, "Dune", "Frank Herbert", "opus", "up")
    store.set_vote(run1, "Dune", "Frank Herbert", "opus", "down")  # change of mind: upsert
    store.set_vote(run2, "Circe", "Madeline Miller", "sonnet", "up")
    store.set_vote(run2, "Piranesi", "Susanna Clarke", "sonnet", "up")
    store.set_vote(run2, "Piranesi", "Susanna Clarke", "sonnet", None)  # taken back
    assert store.votes(run1) == {"Dune": "down"}
    assert store.votes(run2) == {"Circe": "up"}
    assert store.summary() == FeedbackSummary(up=1, down=1)
    assert store.by_model() == {
        "opus": FeedbackSummary(up=0, down=1),
        "sonnet": FeedbackSummary(up=1, down=0),
    }
