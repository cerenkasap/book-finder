"""The public shelf: what visitors are allowed to see, and how it is put together.

These models are the privacy boundary. Notes, ids and sync details never leave the
server because they are simply not fields here.
"""

from __future__ import annotations

from pydantic import BaseModel

from bookfinder.agent.recommender import Pick, Request, Step
from bookfinder.config import settings
from bookfinder.library import normalize_title
from bookfinder.metrics import estimate_cost
from bookfinder.storage.feedback import FeedbackStore, FeedbackSummary
from bookfinder.storage.picks import PickStore, SavedPicks
from bookfinder.storage.reading_log import FinishedBook, ReadingLog
from bookfinder.storage.suggestions import Suggestion, SuggestionStore


class PublicBook(BaseModel):
    """What visitors see. Deliberately no notes, ids or sync details."""

    title: str
    author: str
    finished_on: str
    rating: int | None
    cover_url: str | None
    genres: list[str]
    description: str | None
    spine_color: str | None


class PublicSuggestion(BaseModel):
    title: str
    author: str | None
    suggested_by: str | None
    description: str | None = None
    genres: list[str] = []
    cover_url: str | None = None
    spine_color: str | None = None


class PickRun(BaseModel):
    """How the latest picks were made: shown on the shelf as "How Claude picked these"."""

    run_at: str
    model: str
    seconds: float
    tool_calls: int
    input_tokens: int
    output_tokens: int
    cost_usd: float | None  # None when prices aren't configured
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0
    steps: list[Step]
    requests: list[Request] = []  # tokens and time of each request, for profiling
    dropped_already_read: list[str]
    # Counts only: these titles are free text from Claude, or from a friend I haven't approved.
    dropped_friend_picks: int = 0
    dropped_unsafe: int = 0
    dropped_not_in_catalog: int = 0


class ShelfResponse(BaseModel):
    owner: str
    title: str
    picks: list[Pick] = []  # the recommender agent's latest picks
    pick_run: PickRun | None = None
    pick_feedback: FeedbackSummary | None = None  # my 👍/👎 so far, counts only
    books: list[PublicBook]
    genres: list[str]
    suggestions: list[PublicSuggestion]


def pick_run(saved: SavedPicks) -> PickRun | None:
    run = saved.run
    if run is None:
        return None
    p_in, p_out = settings.recommender_price_in, settings.recommender_price_out
    cost = None
    if p_in is not None and p_out is not None:
        cost = estimate_cost(
            run.input_tokens, run.output_tokens, p_in, p_out,
            cache_read_tokens=run.cache_read_tokens,
            cache_write_tokens=run.cache_write_tokens,
            cache_read_price_per_million=settings.recommender_price_cache_read,
            cache_write_price_per_million=settings.recommender_price_cache_write,
        )  # fmt: skip
    return PickRun(
        run_at=saved.run_at.isoformat(), model=run.model, seconds=run.seconds,
        tool_calls=run.tool_calls, input_tokens=run.input_tokens,
        output_tokens=run.output_tokens, cost_usd=None if cost is None else round(cost, 4),
        cache_read_tokens=run.cache_read_tokens, cache_write_tokens=run.cache_write_tokens,
        steps=run.steps, requests=run.requests,
        dropped_already_read=run.dropped_already_read,
        dropped_friend_picks=len(run.dropped_friend_picks),
        dropped_unsafe=len(run.dropped_unsafe),
        dropped_not_in_catalog=len(run.dropped_not_in_catalog),
    )  # fmt: skip


def open_library_cover(isbn: str | None) -> str | None:
    # Open Library covers on the public page; Hardcover asks public sites using its
    # user-uploaded images to run their own takedown process.
    return f"https://covers.openlibrary.org/b/isbn/{isbn}-L.jpg?default=false" if isbn else None


def public_cover(book: FinishedBook) -> str | None:
    return open_library_cover(book.isbn)


def library_title(owner: str) -> str:
    return "My library" if owner.strip().lower() in ("", "my") else f"{owner}'s library"


def names_list(names: list[str]) -> str:
    """['Ana', 'Ben', 'Cem'] -> 'Ana, Ben and Cem'."""
    return names[0] if len(names) == 1 else ", ".join(names[:-1]) + " and " + names[-1]


def merge_suggestions(rows: list[Suggestion]) -> list[PublicSuggestion]:
    """One spine per book, even when several friends suggest it.

    Rows are grouped by normalized title (dict lookup, O(n)), newest first. The merged
    spine credits everyone who suggested it and uses the first row that has details.
    """
    groups: dict[str, list[Suggestion]] = {}
    for r in rows:
        groups.setdefault(normalize_title(r.title), []).append(r)
    merged = []
    for group in groups.values():
        names = list(dict.fromkeys(r.suggested_by for r in group if r.suggested_by))
        best = next((r for r in group if r.description), group[0])
        merged.append(
            PublicSuggestion(
                title=best.title,
                author=best.author or next((r.author for r in group if r.author), None),
                suggested_by=names_list(names) if names else None,
                description=best.description,
                genres=best.genres,
                cover_url=open_library_cover(best.isbn),
                spine_color=best.spine_color or None,
            )
        )
    return merged


def public_book(b: FinishedBook) -> PublicBook:
    return PublicBook(
        title=b.title,
        author=b.author,
        finished_on=b.finished_on.isoformat(),
        rating=b.rating if settings.public_ratings else None,
        cover_url=public_cover(b),
        genres=b.genres,
        description=b.description,
        spine_color=b.spine_color or None,
    )


def top_genres(books: list[FinishedBook], n: int = 12) -> list[str]:
    """Most-read genres first, ties alphabetical. One dict pass: O(books x genres)."""
    counts: dict[str, int] = {}
    for b in books:
        for g in b.genres:
            counts[g] = counts.get(g, 0) + 1
    return sorted(counts, key=lambda g: (-counts[g], g))[:n]


def build_shelf(
    log: ReadingLog,
    suggestions: SuggestionStore,
    picks: PickStore | None = None,
    feedback: FeedbackStore | None = None,
) -> ShelfResponse:
    books = log.recent(1000)
    saved = picks.latest() if picks else None
    return ShelfResponse(
        owner=settings.owner_name,
        title=library_title(settings.owner_name),
        books=[public_book(b) for b in books],
        genres=top_genres(books),
        suggestions=merge_suggestions(suggestions.by_status("approved", limit=50)),
        picks=saved.picks if saved else [],
        pick_run=pick_run(saved) if saved else None,
        pick_feedback=feedback.summary() if feedback else None,
    )
