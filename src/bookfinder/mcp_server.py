"""MCP server: your reading log as tools that Claude (or any MCP client) can call.

It runs on your machine over stdio and talks to the deployed book-finder API with your
API key, so Claude sees the same live data as the website. No database access or
secrets beyond the key live here.

    BOOKFINDER_MCP_URL=https://<ip>.sslip.io BOOKFINDER_API_KEY=... uv run bookfinder-mcp
"""

from __future__ import annotations

import os
from collections import Counter
from datetime import date
from pathlib import Path
from typing import Literal

import httpx
from mcp.server.mcpserver import MCPServer
from mcp.types import ToolAnnotations
from pydantic import BaseModel

PROMPTS = Path(__file__).resolve().parents[2] / "prompts"
INSTRUCTIONS = (PROMPTS / "mcp_instructions_v1.txt").read_text()

READ_ONLY = ToolAnnotations(read_only_hint=True, open_world_hint=False)
WRITES = ToolAnnotations(read_only_hint=False, destructive_hint=False, open_world_hint=False)


class LoggedBook(BaseModel):
    """What the tools return about a finished book."""

    title: str
    author: str
    finished_on: str
    rating: int | None
    genres: list[str]
    notes: str | None = None


class Stats(BaseModel):
    total: int
    per_year: dict[str, int]
    top_genres: list[tuple[str, int]]
    top_authors: list[tuple[str, int]]
    average_rating: float | None


class Recommendation(BaseModel):
    id: int
    title: str
    author: str | None
    suggested_by: str | None
    message: str | None
    status: str


class BookFinderAPI:
    """Thin client for the book-finder HTTP API. Tests pass a FastAPI TestClient."""

    def __init__(self, client: httpx.Client) -> None:
        self.client = client

    @classmethod
    def from_env(cls) -> BookFinderAPI:
        url = os.environ.get("BOOKFINDER_MCP_URL", "http://127.0.0.1:8000")
        key = os.environ.get("BOOKFINDER_API_KEY", "")
        headers = {"X-API-Key": key} if key else {}
        return cls(httpx.Client(base_url=url, headers=headers, timeout=20))

    def finished(self) -> list[LoggedBook]:
        res = self.client.get("/finished", params={"limit": 1000})
        res.raise_for_status()
        return [LoggedBook.model_validate(b) for b in res.json()]

    def add(self, body: dict[str, object]) -> tuple[LoggedBook, bool]:
        res = self.client.post("/finished", json=body)
        res.raise_for_status()
        data = res.json()
        return LoggedBook.model_validate(data["book"]), bool(data["created"])

    def suggestions(self, status: str) -> list[Recommendation]:
        res = self.client.get("/suggestions", params={"status": status})
        res.raise_for_status()
        return [Recommendation.model_validate(s) for s in res.json()]

    def review(self, suggestion_id: int, action: str) -> str:
        res = self.client.post(f"/suggestions/{suggestion_id}/{action}")
        res.raise_for_status()
        return res.json()["status"]


def compute_stats(books: list[LoggedBook]) -> Stats:
    """One pass with Counters: O(n) over the log."""
    years = Counter(b.finished_on[:4] for b in books)
    genres = Counter(g for b in books for g in b.genres)
    authors = Counter(b.author for b in books)
    ratings = [b.rating for b in books if b.rating]
    return Stats(
        total=len(books),
        per_year=dict(sorted(years.items(), reverse=True)),
        top_genres=genres.most_common(8),
        top_authors=authors.most_common(8),
        average_rating=round(sum(ratings) / len(ratings), 2) if ratings else None,
    )


def match_books(books: list[LoggedBook], query: str) -> list[LoggedBook]:
    """Books whose title, author, genre or notes mention every word of the query."""
    words = query.lower().split()
    hits = []
    for b in books:
        text = " ".join([b.title, b.author, *b.genres, b.notes or ""]).lower()
        if all(w in text for w in words):
            hits.append(b)
    return hits


def build_server(api: BookFinderAPI) -> MCPServer:
    server = MCPServer(name="book-finder", instructions=INSTRUCTIONS)

    @server.tool(annotations=READ_ONLY)
    def reading_history(
        year: int | None = None, genre: str | None = None, limit: int = 50
    ) -> list[LoggedBook]:
        """Books the owner has finished, newest first. Filter by year and/or genre."""
        books = api.finished()
        if year:
            books = [b for b in books if b.finished_on.startswith(str(year))]
        if genre:
            books = [b for b in books if genre.lower() in (g.lower() for g in b.genres)]
        return books[: max(1, min(limit, 1000))]

    @server.tool(annotations=READ_ONLY)
    def reading_stats() -> Stats:
        """Totals per year, favourite genres and authors, and the average rating."""
        return compute_stats(api.finished())

    @server.tool(annotations=READ_ONLY)
    def search_my_books(query: str) -> list[LoggedBook]:
        """Find finished books by words in the title, author, genre or notes.
        Use it to check whether the owner has already read something."""
        return match_books(api.finished(), query)

    @server.tool(annotations=WRITES)
    def log_finished_book(
        title: str,
        author: str,
        finished_on: date | None = None,
        rating: int | None = None,
        notes: str | None = None,
    ) -> str:
        """Add a finished book to the log (defaults to today). Duplicates are ignored."""
        body: dict[str, object] = {"title": title, "author": author, "source": "api"}
        body["finished_on"] = (finished_on or date.today()).isoformat()
        if rating is not None:
            body["rating"] = rating
        if notes:
            body["notes"] = notes
        book, created = api.add(body)
        verb = "Logged" if created else "Already in the log:"
        return f"{verb} {book.title} by {book.author}, finished {book.finished_on}."

    @server.tool(annotations=READ_ONLY)
    def visitor_recommendations(
        status: Literal["pending", "approved", "dismissed"] = "pending",
    ) -> list[Recommendation]:
        """Books that visitors of the public shelf recommended to the owner."""
        return api.suggestions(status)

    @server.tool(annotations=WRITES)
    def review_recommendation(recommendation_id: int, action: Literal["approve", "dismiss"]) -> str:
        """Approve a visitor recommendation (it shows on the public shelf) or dismiss it."""
        return f"Recommendation {recommendation_id} is now {api.review(recommendation_id, action)}."

    return server


def main() -> None:
    build_server(BookFinderAPI.from_env()).run("stdio")


if __name__ == "__main__":
    main()
