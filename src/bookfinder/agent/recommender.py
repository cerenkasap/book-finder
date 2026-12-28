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
import re
import time
from collections.abc import Sequence
from typing import Any, Literal, Protocol

import anthropic
from anthropic import beta_tool
from opentelemetry import trace
from pydantic import BaseModel, Field

from bookfinder.config import settings
from bookfinder.integrations.hardcover import CatalogBook
from bookfinder.library import (
    LoggedBook,
    compute_stats,
    filter_books,
    match_books,
    normalize_title,
)

logger = logging.getLogger("bookfinder.agent.recommender")


def load_prompt(name: str | None = None) -> str:
    # Read when the agent runs, not at import, so a missing file can't stop the whole app.
    return (settings.prompts_dir / f"{name or settings.recommender_prompt}.txt").read_text()


FALLBACK_BETA = "server-side-fallback-2026-07-01"
Effort = Literal["low", "medium", "high", "xhigh", "max"]


class Pick(BaseModel):
    title: str
    author: str
    reason: str = Field(description="One sentence, max 30 words, citing books from the log")


class Picks(BaseModel):
    picks: list[Pick]


class Step(BaseModel):
    """One tool call, as shown on the public shelf. Summaries hold counts and titles only,
    never your private notes."""

    tool: str
    asked: str  # the tool's input, in words
    found: str  # what came back, in a few words


class Request(BaseModel):
    """One request to Claude. Each one reads the whole conversation so far again."""

    input_tokens: int  # everything Claude read, cached or not
    cache_read_tokens: int  # part of input_tokens: repeats, read from the cache (cheap)
    cache_write_tokens: int  # part of input_tokens: new text, stored for the next request
    output_tokens: int
    model_seconds: float  # waiting for Claude
    tool_seconds: float  # then running the tools it asked for
    tools: list[str]


class RunResult(BaseModel):
    picks: list[Pick]
    dropped_already_read: list[str]  # model picks removed by the code check
    dropped_friend_picks: list[str] = []  # already on the friends' shelf, so removed too
    dropped_unsafe: list[str] = []  # failed the safety check (links, oversized text)
    tool_calls: int
    input_tokens: int  # total read, including the two cached parts below
    output_tokens: int
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0
    model: str = ""
    seconds: float = 0.0
    steps: list[Step] = []
    requests: list[Request] = []  # empty for runs saved before this was recorded


class Catalog(Protocol):
    def search_books(self, query: str, limit: int = 10) -> list[CatalogBook]: ...


def _dump(obj: Any) -> str:
    if isinstance(obj, list):
        return json.dumps([o.model_dump() if isinstance(o, BaseModel) else o for o in obj])
    return obj.model_dump_json() if isinstance(obj, BaseModel) else json.dumps(obj)


def _titles(titles: Sequence[str], k: int = 3) -> str:
    shown = ", ".join(titles[:k])
    return shown + (f" and {len(titles) - k} more" if len(titles) > k else "")


def build_tools(
    books: Sequence[LoggedBook], visitor_picks: Sequence[dict[str, Any]], catalog: Catalog | None
) -> tuple[list[Any], list[Step]]:
    """Tools over a fixed snapshot of the log (the eval passes an older snapshot).

    Every call is recorded as a Step, so the shelf can show how the picks were made.
    """
    steps: list[Step] = []

    def log(tool: str, asked: str, found: str) -> None:
        steps.append(Step(tool=tool, asked=asked, found=found))
        # The Anthropic SDK times each request and tool call by itself (no text, only counts).
        trace.get_current_span().set_attributes({"tool.asked": asked, "tool.found": found})

    @beta_tool
    def reading_stats() -> str:
        """Totals per year, favourite genres and authors, and the average rating."""
        stats = compute_stats(books)
        genres = ", ".join(g for g, _ in stats.top_genres[:3]) or "none yet"
        log("reading_stats", "overall stats", f"{stats.total} books; top genres: {genres}")
        return _dump(stats)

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
        out = filter_books(books, year, genre)
        if min_rating:
            out = [b for b in out if (b.rating or 0) >= min_rating]
        filters = [f"year {year}" if year else "", f"genre {genre}" if genre else "",
                   f"rated {min_rating}+" if min_rating else ""]  # fmt: skip
        asked = ", ".join(f for f in filters if f) or "all books"
        log("reading_history", asked, f"{len(out)} books")
        return _dump(out[:60])

    @beta_tool
    def search_my_books(query: str) -> str:
        """Check whether the reader already read a book: matches title, author, genre, notes.

        Args:
            query: Words to look for, e.g. a title or author.
        """
        found = match_books(books, query)[:20]
        seen = f"already read: {_titles([b.title for b in found])}" if found else "not read yet"
        log("search_my_books", query, seen)
        return _dump(found)

    @beta_tool
    def friends_suggestions() -> str:
        """Books friends already recommended. They have their own shelf, so never pick them."""
        log("friends_suggestions", "friends' suggestions", f"{len(visitor_picks)} books")
        # Titles and authors only: visitors' names and notes never reach the model.
        return json.dumps(
            [{"title": v.get("title"), "author": v.get("author")} for v in visitor_picks]
        )

    tools: list[Any] = [reading_stats, reading_history, search_my_books, friends_suggestions]

    if catalog is not None:
        cat = catalog

        @beta_tool
        def search_catalog(query: str) -> str:
            """Search the Hardcover book catalog for candidates. Returns up to 10 books.

            Args:
                query: A theme, title, author or description to search for.
            """
            try:
                hits = cat.search_books(query, 10)
            except Exception as exc:  # let the model try another query
                log("search_catalog", query, "search failed")
                return json.dumps({"error": f"catalog search failed: {exc}"})
            names = _titles([h.title for h in hits])
            log("search_catalog", query, f"{len(hits)} found: {names}" if hits else "nothing")
            short = [  # the agent needs a gist, not the whole blurb or image links
                h.model_copy(
                    update={"description": (h.description or "")[:300] or None}
                ).model_dump(exclude={"isbn", "cover_url"})
                for h in hits
            ]
            return json.dumps(short)

        tools.append(search_catalog)
    return tools, steps


def keep_unread(
    picks: Sequence[Pick], books: Sequence[LoggedBook], n: int, friend_titles: Sequence[str] = ()
) -> tuple[list[Pick], list[str], list[str]]:
    """Drop picks already read, already suggested by a friend, or repeated.

    Returns (kept, dropped as read, dropped as a friend's pick). Set lookups, so
    O(books + friends + picks).
    """
    read = {normalize_title(b.title) for b in books}
    friends = {normalize_title(t) for t in friend_titles}
    seen: set[str] = set()
    kept: list[Pick] = []
    dropped: list[str] = []
    from_friends: list[str] = []
    for p in picks:
        key = normalize_title(p.title)
        if key in read:
            dropped.append(p.title)
        elif key in friends:
            from_friends.append(p.title)
        elif key not in seen:
            seen.add(key)
            kept.append(p)
    return kept[:n], dropped, from_friends


_LINK = re.compile(r"https?://|www\.|\b[\w-]+\.(com|net|org|io|xyz|ru|ly)\b", re.IGNORECASE)


def is_safe(p: Pick) -> bool:
    """Output check: a pick is shown on a public page, so no links and no essays.

    The prompt asks for this too, but text injected through a tool result could
    override a prompt; it can't override this code.
    """
    text = f"{p.title} {p.author} {p.reason}"
    return (
        not _LINK.search(text)
        and len(p.title) <= 200
        and len(p.author) <= 120
        and len(p.reason) <= 400
    )


def recommend(
    client: anthropic.Anthropic,
    books: Sequence[LoggedBook],
    visitor_picks: Sequence[dict[str, Any]] = (),
    catalog: Catalog | None = None,
    *,
    n: int | None = None,
    model: str | None = None,
    effort: Effort | None = None,
    prompt: str | None = None,
    fallbacks: bool = True,
) -> RunResult:
    n = n or settings.recommendations
    tools, steps = build_tools(books, visitor_picks, catalog)
    started = time.monotonic()
    runner = client.beta.messages.tool_runner(
        model=model or settings.recommender_model,
        max_tokens=16000,
        system=load_prompt(prompt),
        tools=tools,
        output_format=Picks,
        output_config={"effort": effort or settings.recommender_effort},
        max_iterations=20,
        # Each request repeats the conversation so far. Caching makes the repeat cheap: the
        # marker moves to the newest message by itself, and lasts 5 minutes (a run takes 15 s).
        cache_control={"type": "ephemeral"},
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
    requests: list[Request] = []
    final = None
    asked = time.monotonic()
    for message in runner:
        answered = time.monotonic()
        # Runs the tools now, so they can be timed; the runner reuses this result.
        runner.generate_tool_call_response()
        done = time.monotonic()
        # The API's input_tokens leaves cached tokens out, so add them back.
        usage = message.usage
        read, written = usage.cache_read_input_tokens or 0, usage.cache_creation_input_tokens or 0
        requests.append(
            Request(
                input_tokens=usage.input_tokens + read + written,
                cache_read_tokens=read,
                cache_write_tokens=written,
                output_tokens=usage.output_tokens,
                model_seconds=round(answered - asked, 2),
                tool_seconds=round(done - answered, 2),
                tools=[b.name for b in message.content if b.type == "tool_use"],
            )
        )
        final, asked = message, done
    if final is None or final.stop_reason != "end_turn":
        raise RuntimeError(f"recommender stopped early: {final.stop_reason if final else None}")
    parsed = getattr(final, "parsed_output", None)
    if not isinstance(parsed, Picks):
        text = next((b.text for b in final.content if b.type == "text"), "")
        parsed = Picks.model_validate_json(text)
    friend_titles = [str(v.get("title", "")) for v in visitor_picks]
    unsafe = [p.title[:80] for p in parsed.picks if not is_safe(p)]
    safe = [p for p in parsed.picks if is_safe(p)]
    kept, dropped, from_friends = keep_unread(safe, books, n, friend_titles)
    return RunResult(
        picks=kept,
        dropped_already_read=dropped,
        dropped_friend_picks=from_friends,
        dropped_unsafe=unsafe,
        tool_calls=len(steps),
        input_tokens=sum(r.input_tokens for r in requests),
        output_tokens=sum(r.output_tokens for r in requests),
        cache_read_tokens=sum(r.cache_read_tokens for r in requests),
        cache_write_tokens=sum(r.cache_write_tokens for r in requests),
        model=final.model,
        seconds=round(time.monotonic() - started, 1),
        steps=steps,
        requests=requests,
    )
