"""Shared test doubles: a scripted Claude, a fake catalog and a tiny reading log.

Nothing here touches the network, so every test is free and deterministic.
"""

import json
from typing import Any

import anthropic
import httpx2

from bookfinder.integrations.hardcover import CatalogBook
from bookfinder.library import LoggedBook

BOOKS = [
    LoggedBook(title="Piranesi", author="Susanna Clarke", finished_on="2026-03-01", rating=5,
               genres=["Fantasy"]),
    LoggedBook(title="The Remains of the Day", author="Kazuo Ishiguro", finished_on="2025-07-12",
               rating=5, genres=["Literary Fiction"]),
]  # fmt: skip


class FakeCatalog:
    """Stands in for Hardcover search; remembers what the agent asked."""

    def __init__(self) -> None:
        self.queries: list[str] = []

    def search_books(self, query: str, limit: int = 10) -> list[CatalogBook]:
        self.queries.append(query)
        return [CatalogBook(title="Klara and the Sun", author="Kazuo Ishiguro", year=2021)]


def message(content: list[dict[str, Any]], stop: str) -> dict[str, Any]:
    """One Messages API response, as the real API would send it."""
    return {
        "id": "msg_1", "type": "message", "role": "assistant", "model": "claude-sonnet-5-6",
        "content": content, "stop_reason": stop, "stop_sequence": None,
        "usage": {"input_tokens": 1000, "output_tokens": 200},
    }  # fmt: skip


def scripted_claude(
    turns: list[dict[str, Any]], requests: list[dict[str, Any]] | None = None
) -> anthropic.Anthropic:
    """A real SDK client whose HTTP calls get the given responses, in order.

    Each request is appended to ``requests`` as {"body": ..., "beta": ...}, so a test
    can check exactly what was sent to Claude.
    """
    sent = requests if requests is not None else []

    def handler(request: httpx2.Request) -> httpx2.Response:
        body = json.loads(request.content)
        sent.append({"body": body, "beta": request.headers.get("anthropic-beta", "")})
        return httpx2.Response(200, json=turns[len(sent) - 1])

    http = anthropic.DefaultHttpxClient(transport=httpx2.MockTransport(handler))
    return anthropic.Anthropic(api_key="test", http_client=http, max_retries=0)
