"""Recommender agent: Claude reads your log through tools and picks what to read next.

Why an agent and not one prompt: the log can be hundreds of books, and good picks need a
few rounds of "look at history -> form a taste hypothesis -> search the catalog -> check
it isn't already read". Tools let Claude pull only what it needs.

The tools are the same questions the MCP server answers (bookfinder.library), plus a
Hardcover catalog search. A final code check drops anything already read, so that rule
holds even if the model slips.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Callable, Sequence
from typing import Any, Literal, Protocol

import anthropic
from anthropic import beta_tool
from pydantic import BaseModel, Field

from bookfinder.config import settings
from bookfinder.hardcover import CatalogBook
from bookfinder.library import (
    LoggedBook,
    compute_stats,
    filter_books,
    match_books,
    normalize_title,
)

logger = logging.getLogger("bookfinder.recommender")


def load_prompt() -> str:
    # Read when the agent runs, not at import, so a missing file can't stop the whole app.
    return (settings.prompts_dir / "recommender_v1.txt").read_text()


FALLBACK_BETA = "server-side-fallback-2026-07-01"
Effort = Literal["low", "medium", "high", "xhigh", "max"]


class Pick(BaseModel):
    title: str
    author: str
    reason: str = Field(description="One sentence, max 30 words, citing books from the log")
    suggested_by: str | None = Field(
        default=None, description="Name of the friend who recommended it, if it came from them"
    )


class Picks(BaseModel):
    picks: list[Pick]


class RunResult(BaseModel):
    picks: list[Pick]
    dropped_already_read: list[str]  # model picks removed by the code check
    tool_calls: int
    input_tokens: int
    output_tokens: int


class Catalog(Protocol):
    def search_books(self, query: str, limit: int = 10) -> list[CatalogBook]: ...


def _dump(obj: Any) -> str:
    if isinstance(obj, list):
        return json.dumps([o.model_dump() if isinstance(o, BaseModel) else o for o in obj])
    return obj.model_dump_json() if isinstance(obj, BaseModel) else json.dumps(obj)


def build_tools(
    books: Sequence[LoggedBook], visitor_picks: Sequence[dict[str, Any]], catalog: Catalog | None
) -> tuple[list[Any], Callable[[], int]]:
    """Tools over a fixed snapshot of the log (the eval passes an older snapshot)."""
    calls = 0

    def count() -> None:
        nonlocal calls
        calls += 1

    @beta_tool
    def reading_stats() -> str:
        """Totals per year, favourite genres and authors, and the average rating."""
        count()
        return _dump(compute_stats(books))

    @beta_tool
    def reading_history(
        year: int | None = None, genre: str | None = None, min_rating: int | None = None
    ) -> str:
        """Finished books, newest first (max 60). Filter by year, genre or minimum rating.

        Args:
            year: Only books finished in this year.
            genre: Only books with this genre.
            min_rating: Only books rated at least this (1-5).
        """
        count()
        out = filter_books(books, year, genre)
        if min_rating:
            out = [b for b in out if (b.rating or 0) >= min_rating]
        return _dump(out[:60])

    @beta_tool
    def search_my_books(query: str) -> str:
        """Check whether the reader already read a book: matches title, author, genre, notes.

        Args:
            query: Words to look for, e.g. a title or author.
        """
        count()
        return _dump(match_books(books, query)[:20])

    @beta_tool
    def visitor_recommendations() -> str:
        """Books that friends recommended on the reader's public shelf."""
        count()
        return json.dumps(list(visitor_picks))

    tools: list[Any] = [reading_stats, reading_history, search_my_books, visitor_recommendations]

    if catalog is not None:
        cat = catalog

        @beta_tool
        def search_catalog(query: str) -> str:
            """Search the Hardcover book catalog for candidates. Returns up to 10 books.

            Args:
                query: A theme, title, author or description to search for.
            """
            count()
            try:
                return _dump(cat.search_books(query, 10))
            except Exception as exc:  # let the model try another query
                return json.dumps({"error": f"catalog search failed: {exc}"})

        tools.append(search_catalog)
    return tools, lambda: calls


def keep_unread(
    picks: Sequence[Pick], books: Sequence[LoggedBook], n: int
) -> tuple[list[Pick], list[str]]:
    """Drop picks already in the log or repeated; O(books + picks) with a set."""
    read = {normalize_title(b.title) for b in books}
    seen: set[str] = set()
    kept: list[Pick] = []
    dropped: list[str] = []
    for p in picks:
        key = normalize_title(p.title)
        if key in read:
            dropped.append(p.title)
        elif key not in seen:
            seen.add(key)
            kept.append(p)
    return kept[:n], dropped


def recommend(
    client: anthropic.Anthropic,
    books: Sequence[LoggedBook],
    visitor_picks: Sequence[dict[str, Any]] = (),
    catalog: Catalog | None = None,
    *,
    n: int | None = None,
    model: str | None = None,
    effort: Effort | None = None,
    fallbacks: bool = True,
) -> RunResult:
    n = n or settings.recommendations
    tools, tool_calls = build_tools(books, visitor_picks, catalog)
    runner = client.beta.messages.tool_runner(
        model=model or settings.recommender_model,
        max_tokens=16000,
        system=load_prompt(),
        tools=tools,
        output_format=Picks,
        output_config={"effort": effort or settings.recommender_effort},
        max_iterations=20,
        messages=[
            {
                "role": "user",
                "content": f"Choose {n} books for me to read next. "
                f"Pick {n + 2} candidates in case some turn out to be already read.",
            }
        ],
        # If a safety check declines, the API retries on a fallback model in the same call.
        betas=[FALLBACK_BETA] if fallbacks else anthropic.omit,
        fallbacks="default" if fallbacks else anthropic.omit,
    )
    input_tokens = output_tokens = 0
    final = None
    for message in runner:
        input_tokens += message.usage.input_tokens
        output_tokens += message.usage.output_tokens
        final = message
    if final is None or final.stop_reason != "end_turn":
        raise RuntimeError(f"recommender stopped early: {final.stop_reason if final else None}")
    parsed = getattr(final, "parsed_output", None)
    if not isinstance(parsed, Picks):
        text = next((b.text for b in final.content if b.type == "text"), "")
        parsed = Picks.model_validate_json(text)
    kept, dropped = keep_unread(parsed.picks, books, n)
    return RunResult(
        picks=kept,
        dropped_already_read=dropped,
        tool_calls=tool_calls(),
        input_tokens=input_tokens,
        output_tokens=output_tokens,
    )
