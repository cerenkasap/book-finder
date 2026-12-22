"""Questions about the reading log, shared by the MCP server and the recommender agent.

Both get the same answers to "what have I read" and "what do I like", so the agent's
tools and the tools Claude Desktop sees can't drift apart.
"""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Sequence

from pydantic import BaseModel


class LoggedBook(BaseModel):
    """A finished book as tools return it."""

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


def compute_stats(books: Sequence[LoggedBook]) -> Stats:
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


def filter_books(
    books: Sequence[LoggedBook], year: int | None = None, genre: str | None = None
) -> list[LoggedBook]:
    out = list(books)
    if year:
        out = [b for b in out if b.finished_on.startswith(str(year))]
    if genre:
        out = [b for b in out if genre.lower() in (g.lower() for g in b.genres)]
    return out


def match_books(books: Sequence[LoggedBook], query: str) -> list[LoggedBook]:
    """Books whose title, author, genre or notes mention every word of the query."""
    words = query.lower().split()
    hits = []
    for b in books:
        text = " ".join([b.title, b.author, *b.genres, b.notes or ""]).lower()
        if all(w in text for w in words):
            hits.append(b)
    return hits


_SUBTITLE = re.compile(r"[:(].*$")
_NON_WORD = re.compile(r"[^a-z0-9]+")


def normalize_title(title: str) -> str:
    """'The Overstory: A Novel' and 'overstory' compare equal. Used for "already read?"."""
    t = _SUBTITLE.sub("", title.lower())
    t = _NON_WORD.sub(" ", t).strip()
    return t.removeprefix("the ").removeprefix("a ").removeprefix("an ")
