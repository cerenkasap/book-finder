"""The MCP tools, run against the real FastAPI app in memory (no network)."""

import asyncio
import json
from collections.abc import Iterator
from typing import Any

import pytest
from fastapi.testclient import TestClient

from bookfinder.config import settings
from bookfinder.main import app
from bookfinder.mcp_server import BookFinderAPI, build_server

KEY = {"X-API-Key": "secret"}
BOOKS = [
    {"title": "Piranesi", "author": "Susanna Clarke", "finished_on": "2025-03-01", "rating": 5,
     "genres": ["Fantasy"]},
    {"title": "Circe", "author": "Madeline Miller", "finished_on": "2025-07-12", "rating": 4,
     "genres": ["Fantasy", "Mythology"]},
    {"title": "Educated", "author": "Tara Westover", "finished_on": "2026-02-02", "rating": 4,
     "genres": ["Memoir"], "notes": "loved the mountain chapters"},
]  # fmt: skip


@pytest.fixture
def server(monkeypatch: pytest.MonkeyPatch) -> Iterator[Any]:
    monkeypatch.setattr(settings, "database_url", None)
    monkeypatch.setattr(settings, "api_key", "secret")
    monkeypatch.setattr(settings, "ntfy_topic", None)
    with TestClient(app, headers=KEY) as client:
        for b in BOOKS:
            client.post("/finished", json=b)
        yield build_server(BookFinderAPI(client))


def call(server: Any, name: str, **args: Any) -> Any:
    result = asyncio.run(server.call_tool(name, args))
    assert not result.is_error, result.content
    data = result.structured_content
    return data["result"] if data and set(data) == {"result"} else data


def test_lists_all_tools_with_safety_hints(server: Any) -> None:
    tools = {t.name: t for t in asyncio.run(server.list_tools())}
    assert set(tools) == {
        "reading_history",
        "reading_stats",
        "search_my_books",
        "log_finished_book",
        "visitor_recommendations",
        "review_recommendation",
    }
    assert tools["reading_stats"].annotations.read_only_hint is True
    assert tools["log_finished_book"].annotations.read_only_hint is False


def test_reading_history_filters(server: Any) -> None:
    assert [b["title"] for b in call(server, "reading_history")] == [
        "Educated",
        "Circe",
        "Piranesi",
    ]
    assert [b["title"] for b in call(server, "reading_history", year=2025, genre="fantasy")] == [
        "Circe",
        "Piranesi",
    ]


def test_reading_stats(server: Any) -> None:
    stats = call(server, "reading_stats")
    assert stats["total"] == 3
    assert stats["per_year"] == {"2026": 1, "2025": 2}
    assert stats["top_genres"][0] == ["Fantasy", 2]
    assert stats["average_rating"] == 4.33


def test_search_my_books_checks_notes_too(server: Any) -> None:
    assert [b["title"] for b in call(server, "search_my_books", query="mountain")] == ["Educated"]
    assert call(server, "search_my_books", query="dune") == []


def test_log_finished_book_and_duplicates(server: Any) -> None:
    args = {"title": "Dune", "author": "Frank Herbert", "finished_on": "2026-12-20"}
    assert call(server, "log_finished_book", **args).startswith("Logged Dune")
    assert call(server, "log_finished_book", **args).startswith("Already in the log")
    assert call(server, "search_my_books", query="dune")[0]["author"] == "Frank Herbert"


def test_visitor_recommendations_review(server: Any) -> None:
    client = TestClient(app)  # a visitor: no key
    client.post("/api/suggestions", json={"title": "Babel", "author": "R. F. Kuang"})
    [pending] = call(server, "visitor_recommendations")
    assert pending["title"] == "Babel"
    msg = call(server, "review_recommendation", recommendation_id=pending["id"], action="approve")
    assert msg.endswith("approved.")
    assert call(server, "visitor_recommendations") == []
    assert [r["title"] for r in call(server, "visitor_recommendations", status="approved")] == [
        "Babel"
    ]


def test_tool_output_is_json_text_too(server: Any) -> None:
    result = asyncio.run(server.call_tool("reading_stats", {}))
    assert json.loads(result.content[0].text)["total"] == 3
