import json
from datetime import UTC, date, datetime
from typing import Any

import httpx
import pytest

from bookfinder.integrations.hardcover import (
    HardcoverClient,
    HardcoverError,
    sync,
    to_finished_book,
)
from bookfinder.storage.reading_log import FinishedBookIn, InMemoryReadingLog


def user_book(id: int, updated_at: str, **overrides: Any) -> dict[str, Any]:
    row: dict[str, Any] = {
        "id": id,
        "rating": 4.5,
        "review_raw": "Loved it.",
        "last_read_date": "2026-12-10",
        "first_read_date": "2026-12-01",
        "date_added": "2026-11-01",
        "updated_at": updated_at,
        "edition": {"isbn_13": "9780571364879", "isbn_10": None},
        "book": {
            "title": "Klara and the Sun",
            "description": "An Artificial Friend watches the world.",
            "image": {"url": "https://assets.hardcover.app/klara.jpg"},
            "genres": [
                {"tag": "Fiction"},
                {"tag": "Science Fiction"},
                {"tag": "Fiction"},
                {"tag": "Literary"},
                {"tag": "Dystopia"},
            ],
            "contributions": [{"author": {"name": "Kazuo Ishiguro"}}],
        },
    }
    row.update(overrides)
    return row


class FakeHardcover:
    """Stands in for api.hardcover.app: answers `me` and filters user_books by updated_at."""

    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self.rows = rows
        self.requests: list[dict[str, Any]] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        assert request.headers["authorization"] == "Bearer tok"
        body = json.loads(request.content)
        self.requests.append(body)
        if "me {" in body["query"]:
            return httpx.Response(200, json={"data": {"me": [{"id": 42}]}})
        v = body["variables"]
        assert v["userId"] == 42
        matching = [r for r in self.rows if r["updated_at"] > v["since"].replace("+00:00", "Z")]
        page = matching[v["offset"] : v["offset"] + v["limit"]]
        return httpx.Response(200, json={"data": {"user_books": page}})

    def client(self, token: str = "tok") -> HardcoverClient:
        return HardcoverClient(token, transport=httpx.MockTransport(self.handler))


def test_maps_a_user_book() -> None:
    book = to_finished_book(user_book(7, "2026-12-10T10:00:00Z"))
    assert book == FinishedBookIn(
        title="Klara and the Sun",
        author="Kazuo Ishiguro",
        finished_on=date(2026, 12, 10),
        rating=5,  # 4.5 rounds half up
        notes="Loved it.",
        isbn="9780571364879",
        source="hardcover",
        hardcover_id=7,
        description="An Artificial Friend watches the world.",
        cover_url="https://assets.hardcover.app/klara.jpg",
        genres=["Fiction", "Science Fiction", "Literary"],  # deduped, top 3
    )


def test_mapping_fallbacks_and_skips() -> None:
    no_dates = user_book(1, "x", last_read_date=None, first_read_date=None, rating=0)
    book = to_finished_book(no_dates)
    assert book is not None
    assert book.finished_on == date(2026, 11, 1)  # falls back to date_added
    assert book.rating is None  # 0 = unrated
    many = user_book(
        2,
        "x",
        book={
            "title": "Good Omens",
            "contributions": [
                {"author": {"name": "Terry Pratchett"}},
                {"author": {"name": "Neil Gaiman"}},
            ],
        },
    )
    assert to_finished_book(many).author == "Terry Pratchett, Neil Gaiman"  # type: ignore[union-attr]
    assert to_finished_book(user_book(3, "x", book={"title": "", "contributions": []})) is None


def test_sync_pages_and_is_incremental(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("bookfinder.integrations.hardcover.PAGE_SIZE", 2)
    rows = [
        user_book(
            i,
            f"2026-12-0{i}T00:00:00Z",
            book={
                "title": f"Book {i}",
                "description": None,
                "contributions": [{"author": {"name": "A"}}],
            },
        )
        for i in range(1, 6)
    ]
    fake = FakeHardcover(rows)
    log = InMemoryReadingLog()

    first = sync(fake.client(), log)
    assert (first.fetched, first.created, first.updated) == (5, 5, 0)
    assert len(fake.requests) == 1 + 3  # me + pages of 2, 2, 1
    assert len(log.recent()) == 5

    # Nothing changed: one cheap page, nothing written.
    fake.requests.clear()
    again = sync(fake.client(), log)
    assert again.fetched == 0
    assert len(fake.requests) == 2

    # Rating changed in the app: the row is updated, not duplicated.
    rows[0] = {**rows[0], "rating": 2, "updated_at": "2026-12-09T00:00:00Z"}
    changed = sync(fake.client(), log)
    assert (changed.created, changed.updated) == (0, 1)
    assert len(log.recent()) == 5
    assert next(b for b in log.recent() if b.title == "Book 1").rating == 2

    # full=True ignores the cursor and re-reads everything.
    everything = sync(fake.client(), log, full=True)
    assert (everything.fetched, everything.created, everything.updated) == (5, 0, 5)


def test_books_synced_before_genres_get_them_once() -> None:
    """Old rows were synced without genres; the next sync re-reads everything once."""
    log = InMemoryReadingLog()
    fake = FakeHardcover([user_book(1, "2026-12-01T00:00:00Z")])
    log.upsert_synced(to_finished_book({**fake.rows[0], "book": {**fake.rows[0]["book"],
                                                                  "genres": []}}))  # fmt: skip
    log.set_cursor("hardcover", datetime(2026, 12, 2, tzinfo=UTC))  # an old, up-to-date sync
    assert log.recent()[0].genres == []

    first = sync(fake.client(), log)
    assert first.updated == 1  # re-read despite the cursor
    assert log.recent()[0].genres == ["Fiction", "Science Fiction", "Literary"]

    fake.requests.clear()
    assert sync(fake.client(), log).fetched == 0  # only once: back to incremental


def test_genres_accept_the_whole_tags_object() -> None:
    row = user_book(1, "2026-12-01T00:00:00Z")
    row["book"]["genres"] = {"Genre": [{"tag": "Thriller"}], "Mood": [{"tag": "tense"}]}
    book = to_finished_book(row)
    assert book is not None and book.genres == ["Thriller"]


def test_sync_adopts_a_book_logged_by_hand() -> None:
    log = InMemoryReadingLog()
    log.add(
        FinishedBookIn(
            title="Klara and the Sun",
            author="Kazuo Ishiguro",
            finished_on=date(2026, 12, 10),
            source="form",
        )
    )
    result = sync(FakeHardcover([user_book(7, "2026-12-10T10:00:00Z")]).client(), log)
    assert (result.created, result.updated) == (0, 1)
    [book] = log.recent()
    assert book.hardcover_id == 7 and book.rating == 5


def test_token_prefix_is_optional() -> None:
    fake = FakeHardcover([])
    assert fake.client("Bearer tok").user_id() == 42
    assert fake.client("tok").user_id() == 42


def test_api_errors_raise() -> None:
    def denied(_: httpx.Request) -> httpx.Response:
        return httpx.Response(403, json={"error": "insufficient_scope", "scope": "read:library"})

    def gql_error(_: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"errors": [{"message": "field not found"}]})

    for handler in (denied, gql_error):
        client = HardcoverClient("tok", transport=httpx.MockTransport(handler))
        with pytest.raises(HardcoverError):
            client.user_id()


def test_heartbeat_is_best_effort(monkeypatch: pytest.MonkeyPatch) -> None:
    from bookfinder.integrations.hardcover import SyncResult, ping_heartbeat

    calls: list[str] = []

    def fake_get(url: str, **kwargs: Any) -> None:
        calls.append(url)
        raise httpx.ConnectError("kuma down")

    monkeypatch.setattr(httpx, "get", fake_get)
    result = SyncResult(fetched=1, created=1, updated=0, skipped=0)
    ping_heartbeat(None, result)  # unset: no call
    ping_heartbeat("https://kuma.example/api/push/abc", result)  # error swallowed
    assert calls == ["https://kuma.example/api/push/abc"]
