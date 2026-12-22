"""The agent loop against a scripted fake API: no network, no key, no cost."""

import json
from typing import Any

import anthropic
import httpx2

from bookfinder.hardcover import CatalogBook, HardcoverClient
from bookfinder.library import LoggedBook, normalize_title
from bookfinder.recommender import Pick, keep_unread, recommend

BOOKS = [
    LoggedBook(title="Piranesi", author="Susanna Clarke", finished_on="2026-03-01", rating=5,
               genres=["Fantasy"]),
    LoggedBook(title="The Remains of the Day", author="Kazuo Ishiguro", finished_on="2025-07-12",
               rating=5, genres=["Literary Fiction"]),
]  # fmt: skip


class FakeCatalog:
    def __init__(self) -> None:
        self.queries: list[str] = []

    def search_books(self, query: str, limit: int = 10) -> list[CatalogBook]:
        self.queries.append(query)
        return [CatalogBook(title="Klara and the Sun", author="Kazuo Ishiguro", year=2021)]


def message(content: list[dict[str, Any]], stop: str) -> dict[str, Any]:
    return {
        "id": "msg_1", "type": "message", "role": "assistant", "model": "claude-sonnet-5-6",
        "content": content, "stop_reason": stop, "stop_sequence": None,
        "usage": {"input_tokens": 1000, "output_tokens": 200},
    }  # fmt: skip


FINAL = {
    "picks": [
        {"title": "Klara and the Sun", "author": "Kazuo Ishiguro",
         "reason": "Same quiet ache as The Remains of the Day."},
        {"title": "Piranesi (Special Edition)", "author": "Susanna Clarke", "reason": "Loved it."},
        {"title": "Jonathan Strange & Mr Norrell", "author": "Susanna Clarke",
         "reason": "More of Clarke's strange magic."},
    ]
}  # fmt: skip


def fake_client(requests: list[dict[str, Any]]) -> anthropic.Anthropic:
    turns = [
        message(
            [
                {"type": "tool_use", "id": "t1", "name": "reading_stats", "input": {}},
                {"type": "tool_use", "id": "t2", "name": "search_catalog",
                 "input": {"query": "quiet novels about memory"}},
            ],
            "tool_use",
        ),
        message([{"type": "text", "text": json.dumps(FINAL)}], "end_turn"),
    ]  # fmt: skip

    def handler(request: httpx2.Request) -> httpx2.Response:
        body = json.loads(request.content)
        requests.append({"body": body, "beta": request.headers.get("anthropic-beta", "")})
        return httpx2.Response(200, json=turns[len(requests) - 1])

    http = anthropic.DefaultHttpxClient(transport=httpx2.MockTransport(handler))
    return anthropic.Anthropic(api_key="test", http_client=http, max_retries=0)


def test_agent_drops_books_already_read_and_friends_picks() -> None:
    requests: list[dict[str, Any]] = []
    catalog = FakeCatalog()
    visitors = [{"title": "Jonathan Strange & Mr Norrell", "suggested_by": "Deniz"}]
    result = recommend(fake_client(requests), BOOKS, visitors, catalog, n=5)

    # Friends' books have their own shelf, so the code removes them from Claude's picks.
    assert [p.title for p in result.picks] == ["Klara and the Sun"]
    assert result.dropped_already_read == ["Piranesi (Special Edition)"]
    assert result.dropped_friend_picks == ["Jonathan Strange & Mr Norrell"]
    assert result.tool_calls == 2 and catalog.queries == ["quiet novels about memory"]
    assert (result.input_tokens, result.output_tokens) == (2000, 400)
    assert result.model == "claude-sonnet-5-6"
    assert [(s.tool, s.asked, s.found) for s in result.steps] == [
        ("reading_stats", "overall stats", "2 books; top genres: Fantasy, Literary Fiction"),
        ("search_catalog", "quiet novels about memory", "1 found: Klara and the Sun"),
    ]

    first, second = requests
    assert first["body"]["model"] == "claude-sonnet-5-6"
    assert first["body"]["fallbacks"] == "default"
    assert "server-side-fallback-2026-07-01" in first["beta"]
    assert {t["name"] for t in first["body"]["tools"]} == {
        "reading_stats", "reading_history", "search_my_books",
        "friends_suggestions", "search_catalog",
    }  # fmt: skip
    results = [b for b in second["body"]["messages"][-1]["content"] if b["type"] == "tool_result"]
    stats = json.loads(results[0]["content"][0]["text"] if isinstance(results[0]["content"], list)
                       else results[0]["content"])  # fmt: skip
    assert stats["total"] == 2


def test_keep_unread_dedupes_and_caps() -> None:
    picks = [Pick(title=t, author="A", reason="r") for t in ["A", "a!", "B", "Piranesi", "C"]]
    kept, dropped, friends = keep_unread(picks, BOOKS, n=2, friend_titles=["b: a novel"])
    assert [p.title for p in kept] == ["A", "C"]
    assert dropped == ["Piranesi"] and friends == ["B"]


def test_normalize_title() -> None:
    assert normalize_title("The Overstory: A Novel") == normalize_title("overstory")
    assert normalize_title("Klara and the Sun (Hardcover)") == "klara and the sun"


def test_catalog_search_parses_hits() -> None:
    import httpx

    def hc(request: httpx.Request) -> httpx.Response:
        doc = {"title": "Dune", "author_names": ["Frank Herbert"], "release_year": 1965,
               "genres": ["Science fiction"], "users_read_count": 9000}  # fmt: skip
        hits = {"hits": [{"document": doc}, {"document": {"title": "No author"}}]}
        return httpx.Response(200, json={"data": {"search": {"results": hits}}})

    client = HardcoverClient(token="t", transport=httpx.MockTransport(hc))
    [book] = client.search_books("dune")
    assert (book.title, book.author, book.year, book.readers) == (
        "Dune",
        "Frank Herbert",
        1965,
        9000,
    )


def test_recommend_endpoint_saves_picks_for_the_shelf(monkeypatch: Any) -> None:
    from fastapi.testclient import TestClient

    from bookfinder.config import settings
    from bookfinder.main import app

    monkeypatch.setattr(settings, "database_url", None)
    monkeypatch.setattr(settings, "api_key", "secret")
    monkeypatch.setattr(settings, "ntfy_topic", None)
    monkeypatch.setattr(settings, "recommender_price_in", 4.0)
    monkeypatch.setattr(settings, "recommender_price_out", 20.0)
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    key = {"X-API-Key": "secret"}
    with TestClient(app) as client:
        assert client.post("/recommend", headers=key).status_code == 503  # no Claude key
        for b in BOOKS:
            client.post("/finished", json=b.model_dump(), headers=key)
        app.state.anthropic = fake_client([])
        assert client.post("/recommend").status_code == 401  # needs the key
        res = client.post("/recommend", headers=key)
        assert res.status_code == 200, res.text
        shelf = client.get("/api/shelf").json()
        picks = shelf["picks"]
        run = shelf["pick_run"]
        assert run["model"] == "claude-sonnet-5-6" and run["tool_calls"] == len(run["steps"])
        assert run["cost_usd"] == 0.016  # (2000 * $4 + 400 * $20) per million tokens
        assert run["dropped_already_read"] == ["Piranesi (Special Edition)"]
        assert [p["title"] for p in picks] == ["Klara and the Sun", "Jonathan Strange & Mr Norrell"]
        assert picks[0]["reason"].startswith("Same quiet ache")


def test_picks_run_only_after_a_new_book() -> None:
    from datetime import UTC, datetime, timedelta

    from bookfinder.main import picks_due
    from bookfinder.picks import SavedPicks
    from bookfinder.reading_log import FinishedBook

    now = datetime(2026, 12, 22, 12, tzinfo=UTC)

    def book(logged: datetime) -> FinishedBook:
        return FinishedBook(
            id=1, title="Dune", author="Frank Herbert", finished_on=logged.date(), created_at=logged
        )

    saved = SavedPicks(run_at=now - timedelta(days=3), picks=[])
    old, new = book(now - timedelta(days=10)), book(now - timedelta(hours=2))
    assert not picks_due(saved, [], now, 1)  # empty log
    assert picks_due(None, [old], now, 1)  # first run
    assert not picks_due(saved, [old], now, 1)  # nothing new: no run, no cost
    assert picks_due(saved, [old, new], now, 1)  # a new book since the last picks
    recent = SavedPicks(run_at=now - timedelta(hours=5), picks=[])
    assert not picks_due(recent, [book(now - timedelta(hours=1))], now, 1)  # wait a day
