from __future__ import annotations

import asyncio
import hmac
import logging
import os
import time
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from html import escape
from pathlib import Path
from typing import Annotated, Any

import anthropic
from fastapi import (
    BackgroundTasks,
    Depends,
    FastAPI,
    Header,
    HTTPException,
    Query,
    Request,
    Response,
)
from fastapi.responses import HTMLResponse, RedirectResponse
from pydantic import BaseModel

from bookfinder.book_details import enrich_suggestions
from bookfinder.config import settings
from bookfinder.covers import fill_spine_colors
from bookfinder.hardcover import (
    HardcoverClient,
    HardcoverError,
    SyncResult,
    ping_heartbeat,
    sync,
)
from bookfinder.library import LoggedBook, normalize_title
from bookfinder.notify import push
from bookfinder.picks import InMemoryPickStore, PickStore, PostgresPickStore, SavedPicks
from bookfinder.reading_log import (
    FinishedBook,
    FinishedBookIn,
    InMemoryReadingLog,
    PostgresReadingLog,
    ReadingLog,
)
from bookfinder.recommender import Pick, RunResult, Step, recommend
from bookfinder.search import Book, SearchIndex, load_books
from bookfinder.suggestions import (
    InMemorySuggestionStore,
    PostgresSuggestionStore,
    RateLimiter,
    Status,
    Suggestion,
    SuggestionIn,
    SuggestionStore,
)

logger = logging.getLogger("bookfinder")


class SearchHit(BaseModel):
    book: Book
    score: int


class SearchResponse(BaseModel):
    query: str
    results: list[SearchHit]


class FinishedResponse(BaseModel):
    book: FinishedBook
    created: bool


FORM_HTML = Path(__file__).with_name("static").joinpath("finished.html")


def make_reading_log() -> ReadingLog:
    if settings.database_url:
        log = PostgresReadingLog(settings.database_url)
        log.init_schema()
        return log
    logger.warning("BOOKFINDER_DATABASE_URL not set: reading log is in memory only")
    return InMemoryReadingLog()


def make_hardcover_client() -> HardcoverClient | None:
    return HardcoverClient(settings.hardcover_token) if settings.hardcover_token else None


class SyncStatus(BaseModel):
    """What the page shows next to the Sync button. Kept in memory: resets on restart."""

    enabled: bool
    auto_minutes: int | None
    last_run_at: datetime | None = None
    last_result: SyncResult | None = None
    last_error: str | None = None


def run_sync(
    client: HardcoverClient,
    log: ReadingLog,
    status: SyncStatus,
    *,
    full: bool = False,
    suggestions: SuggestionStore | None = None,
) -> SyncResult:
    """One sync plus bookkeeping, shared by the button and the timer."""
    status.last_run_at = datetime.now(UTC)
    try:
        result = sync(client, log, full=full)
    except Exception as exc:
        status.last_error = str(exc)[:300]
        raise
    status.last_result, status.last_error = result, None
    ping_heartbeat(settings.heartbeat_url, result)
    try:
        fill_spine_colors(log)
    except Exception:  # cosmetic; never fail a sync over it
        logger.exception("cover colours failed")
    if suggestions is not None:
        try:
            enrich_suggestions(suggestions, client)
        except Exception:  # cosmetic too
            logger.exception("suggestion details failed")
    return result


async def sync_forever(
    client: HardcoverClient,
    log: ReadingLog,
    status: SyncStatus,
    minutes: int,
    suggestions: SuggestionStore | None = None,
) -> None:
    """Background loop. sync() is blocking I/O, so it runs in a worker thread."""
    while True:
        try:
            await asyncio.to_thread(run_sync, client, log, status, suggestions=suggestions)
        except Exception:  # keep the loop alive; the next run retries
            logger.exception("hardcover sync failed")
        await asyncio.sleep(minutes * 60)


def run_recommender(state: Any) -> RunResult:
    """One agent run over the current log; saves the picks and pings your phone."""
    books = [
        LoggedBook.model_validate(b.model_dump() | {"finished_on": b.finished_on.isoformat()})
        for b in state.reading_log.recent(1000)
    ]
    friends = [  # titles only: names and notes are typed by visitors, so they stay out
        {"title": s.title, "author": s.author}
        for status in ("approved", "pending")
        for s in state.suggestions.by_status(status, limit=50)
    ]
    result = recommend(state.anthropic, books, friends, state.hardcover)
    state.picks.replace(result.picks, result)
    logger.info(
        "recommender picks=%d dropped=%d tool_calls=%d tokens_in=%d tokens_out=%d",
        len(result.picks), len(result.dropped_already_read), result.tool_calls,
        result.input_tokens, result.output_tokens,
    )  # fmt: skip
    if result.picks:
        push("New picks for you 📚", "\n".join(f"{p.title} by {p.author}" for p in result.picks))
    return result


def picks_due(
    saved: SavedPicks | None, books: list[FinishedBook], now: datetime, min_days: int
) -> bool:
    """New picks only after a newly logged book, so a quiet month costs nothing."""
    if not books:
        return False
    if saved is None:
        return True
    newest = max(b.created_at for b in books)
    return newest > saved.run_at and now - saved.run_at >= timedelta(days=min_days)


async def recommend_forever(state: Any, min_days: int) -> None:
    """Check every hour whether a new book has been logged since the last picks."""
    while True:
        books = state.reading_log.recent(1000)
        if picks_due(state.picks.latest(), books, datetime.now(UTC), min_days):
            try:
                await asyncio.to_thread(run_recommender, state)
            except Exception:
                logger.exception("recommender failed")
        await asyncio.sleep(3600)


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncGenerator[None]:
    app.state.index = SearchIndex(load_books(settings.data_path))
    app.state.reading_log = make_reading_log()
    app.state.suggestions = (
        PostgresSuggestionStore(settings.database_url)
        if settings.database_url
        else InMemorySuggestionStore()
    )
    app.state.suggest_limiter = RateLimiter(limit=5, window=3600)
    app.state.picks = (
        PostgresPickStore(settings.database_url) if settings.database_url else InMemoryPickStore()
    )
    # The SDK reads ANTHROPIC_API_KEY itself; without it the recommender stays off.
    app.state.anthropic = anthropic.Anthropic() if os.environ.get("ANTHROPIC_API_KEY") else None
    app.state.hardcover = make_hardcover_client()
    auto = settings.hardcover_sync_minutes if app.state.hardcover else None
    app.state.sync_status = SyncStatus(enabled=app.state.hardcover is not None, auto_minutes=auto)
    task = None
    if app.state.hardcover and auto:
        task = asyncio.create_task(
            sync_forever(
                app.state.hardcover,
                app.state.reading_log,
                app.state.sync_status,
                auto,
                app.state.suggestions,
            )
        )
    rec_task = None
    if app.state.anthropic and settings.recommend_min_days is not None:
        rec_task = asyncio.create_task(recommend_forever(app.state, settings.recommend_min_days))
    yield
    for t in (task, rec_task):
        if t:
            t.cancel()


app = FastAPI(title="Book Finder", version="0.1.0", lifespan=lifespan)


@app.middleware("http")
async def log_latency(
    request: Request, call_next: Callable[[Request], Awaitable[Response]]
) -> Response:
    start = time.perf_counter()
    response = await call_next(request)
    ms = (time.perf_counter() - start) * 1000
    logger.info("request path=%s status=%s ms=%.1f", request.url.path, response.status_code, ms)
    return response


@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok"}


@app.get("/search", response_model=SearchResponse)
def search(
    request: Request,
    q: str = Query(min_length=1, max_length=200),
    k: int = Query(default=settings.default_k, ge=1, le=20),
) -> SearchResponse:
    index: SearchIndex = request.app.state.index
    hits = [SearchHit(book=b, score=s) for b, s in index.search(q, k)]
    return SearchResponse(query=q, results=hits)


def get_reading_log(request: Request) -> ReadingLog:
    return request.app.state.reading_log


def require_api_key(x_api_key: Annotated[str | None, Header()] = None) -> None:
    """Write endpoints need the key once deployed. compare_digest avoids timing leaks."""
    if settings.api_key is None:
        return
    if x_api_key is None or not hmac.compare_digest(x_api_key, settings.api_key):
        raise HTTPException(status_code=401, detail="Missing or wrong X-API-Key")


LogDep = Annotated[ReadingLog, Depends(get_reading_log)]


@app.get("/", include_in_schema=False)
def home() -> RedirectResponse:
    """Visitors land on the public shelf; your private page lives at /me."""
    return RedirectResponse("/shelf" if settings.public_shelf else "/me")


@app.get("/me", response_class=HTMLResponse, include_in_schema=False)
def finished_form() -> str:
    return FORM_HTML.read_text()


@app.post(
    "/finished",
    response_model=FinishedResponse,
    status_code=201,
    dependencies=[Depends(require_api_key)],
)
def add_finished(book: FinishedBookIn, log: LogDep, response: Response) -> FinishedResponse:
    row, created = log.add(book)
    if not created:
        response.status_code = 200
    return FinishedResponse(book=row, created=created)


# Reading history is personal, so reads need the key too once one is set.
@app.get("/finished", response_model=list[FinishedBook], dependencies=[Depends(require_api_key)])
def list_finished(log: LogDep, limit: int = Query(default=50, ge=1, le=1000)) -> list[FinishedBook]:
    return log.recent(limit)


@app.post(
    "/sync/hardcover",
    response_model=SyncResult,
    dependencies=[Depends(require_api_key)],
)
def sync_hardcover(request: Request, log: LogDep, full: bool = False) -> SyncResult:
    """full=true re-reads your whole Hardcover history instead of only changes."""
    client: HardcoverClient | None = request.app.state.hardcover
    if client is None:
        raise HTTPException(status_code=503, detail="Set BOOKFINDER_HARDCOVER_TOKEN to enable sync")
    try:
        return run_sync(
            client,
            log,
            request.app.state.sync_status,
            full=full,
            suggestions=request.app.state.suggestions,
        )
    except HardcoverError as exc:
        logger.warning("hardcover sync failed: %s", exc)
        raise HTTPException(status_code=502, detail=str(exc)) from exc


@app.get("/sync/status", response_model=SyncStatus, dependencies=[Depends(require_api_key)])
def sync_status(request: Request) -> SyncStatus:
    return request.app.state.sync_status


# ---------------------------------------------------------------- public shelf

SHELF_HTML = Path(__file__).with_name("static").joinpath("shelf.html")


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
    steps: list[Step]
    dropped_already_read: list[str]
    dropped_friend_picks: list[str] = []
    dropped_unsafe: list[str] = []


def pick_run(saved: SavedPicks) -> PickRun | None:
    run = saved.run
    if run is None:
        return None
    p_in, p_out = settings.recommender_price_in, settings.recommender_price_out
    cost = None
    if p_in is not None and p_out is not None:
        cost = round((run.input_tokens * p_in + run.output_tokens * p_out) / 1e6, 4)
    return PickRun(
        run_at=saved.run_at.isoformat(), model=run.model, seconds=run.seconds,
        tool_calls=run.tool_calls, input_tokens=run.input_tokens,
        output_tokens=run.output_tokens, cost_usd=cost, steps=run.steps,
        dropped_already_read=run.dropped_already_read,
        dropped_friend_picks=run.dropped_friend_picks,
        dropped_unsafe=run.dropped_unsafe,
    )  # fmt: skip


class ShelfResponse(BaseModel):
    owner: str
    title: str
    picks: list[Pick] = []  # the recommender agent's latest picks
    pick_run: PickRun | None = None
    books: list[PublicBook]
    genres: list[str]
    suggestions: list[PublicSuggestion]


def open_library_cover(isbn: str | None) -> str | None:
    # Open Library covers on the public page; Hardcover asks public sites using its
    # user-uploaded images to run their own takedown process.
    return f"https://covers.openlibrary.org/b/isbn/{isbn}-L.jpg?default=false" if isbn else None


def public_cover(book: FinishedBook) -> str | None:
    return open_library_cover(book.isbn)


def library_title(owner: str) -> str:
    return "My library" if owner.strip().lower() in ("", "my") else f"{owner}'s library"


def require_public_shelf() -> None:
    if not settings.public_shelf:
        raise HTTPException(status_code=404, detail="Not found")


def get_suggestions(request: Request) -> SuggestionStore:
    return request.app.state.suggestions


SuggestionsDep = Annotated[SuggestionStore, Depends(get_suggestions)]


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


def build_shelf(
    log: ReadingLog, suggestions: SuggestionStore, picks: PickStore | None = None
) -> ShelfResponse:
    books = log.recent(1000)
    saved = picks.latest() if picks else None
    counts: dict[str, int] = {}
    for b in books:
        for g in b.genres:
            counts[g] = counts.get(g, 0) + 1
    return ShelfResponse(
        owner=settings.owner_name,
        title=library_title(settings.owner_name),
        books=[
            PublicBook(
                title=b.title,
                author=b.author,
                finished_on=b.finished_on.isoformat(),
                rating=b.rating if settings.public_ratings else None,
                cover_url=public_cover(b),
                genres=b.genres,
                description=b.description,
                spine_color=b.spine_color or None,
            )
            for b in books
        ],
        genres=sorted(counts, key=lambda g: (-counts[g], g))[:12],
        suggestions=merge_suggestions(suggestions.by_status("approved", limit=50)),
        picks=saved.picks if saved else [],
        pick_run=pick_run(saved) if saved else None,
    )


@app.get("/api/shelf", response_model=ShelfResponse, dependencies=[Depends(require_public_shelf)])
def shelf_data(log: LogDep, suggestions: SuggestionsDep, request: Request) -> ShelfResponse:
    return build_shelf(log, suggestions, request.app.state.picks)


@app.post("/recommend", response_model=RunResult, dependencies=[Depends(require_api_key)])
def recommend_now(request: Request) -> RunResult:
    """Run the recommender agent now (it also runs on its own every few days)."""
    if request.app.state.anthropic is None:
        raise HTTPException(status_code=503, detail="Set ANTHROPIC_API_KEY to enable picks")
    try:
        return run_recommender(request.app.state)
    except anthropic.APIStatusError as exc:
        raise HTTPException(status_code=502, detail=f"Claude API error: {exc.message}") from exc
    except anthropic.APIConnectionError as exc:
        raise HTTPException(status_code=502, detail="Couldn't reach the Claude API") from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc


@app.get(
    "/shelf",
    response_class=HTMLResponse,
    include_in_schema=False,
    dependencies=[Depends(require_public_shelf)],
)
def shelf_page(request: Request, log: LogDep) -> str:
    """Fill the share-preview tags server side: link previews don't run JavaScript."""
    books = log.recent(1000)
    title = library_title(settings.owner_name)
    description = f"{len(books)} books read. Have a look, and suggest what to read next."
    image = next((c for c in (public_cover(b) for b in books) if c), "")
    html = SHELF_HTML.read_text()
    for key, value in {
        "{{TITLE}}": title,
        "{{DESCRIPTION}}": description,
        "{{IMAGE}}": image.replace("?default=false", ""),
        "{{URL}}": str(request.url),
    }.items():
        html = html.replace(key, escape(value, quote=True))
    return html


def client_ip(request: Request) -> str:
    # Behind Caddy the real visitor is the first X-Forwarded-For entry. The API port
    # is not published in production, so this header can't be forged from outside.
    forwarded = request.headers.get("x-forwarded-for", "")
    return forwarded.split(",")[0].strip() or (request.client.host if request.client else "?")


@app.post(
    "/api/suggestions",
    status_code=201,
    dependencies=[Depends(require_public_shelf)],
)
def suggest_book(s: SuggestionIn, request: Request, suggestions: SuggestionsDep) -> dict[str, str]:
    if s.website:  # honeypot filled: pretend it worked so bots don't adapt
        return {"status": "received"}
    if not request.app.state.suggest_limiter.allow(client_ip(request)):
        raise HTTPException(status_code=429, detail="Too many suggestions. Try again later.")
    row = suggestions.add(s)
    who = row.suggested_by or "Someone"
    book = row.title + (f" by {row.author}" if row.author else "")
    host = request.headers.get("host", "")
    push(
        "New book suggestion",
        f"{who} suggests: {book}" + (f'\n"{row.message}"' if row.message else ""),
        click=f"https://{host}/me" if "." in host else None,  # where you approve it
    )
    return {"status": "received"}


@app.get("/suggestions", response_model=list[Suggestion], dependencies=[Depends(require_api_key)])
def list_suggestions(suggestions: SuggestionsDep, status: Status = "pending") -> list[Suggestion]:
    return suggestions.by_status(status)


@app.post("/suggestions/{suggestion_id}/{action}", dependencies=[Depends(require_api_key)])
def review_suggestion(
    suggestion_id: int,
    action: str,
    suggestions: SuggestionsDep,
    request: Request,
    background: BackgroundTasks,
) -> dict[str, str]:
    new_status: dict[str, Status] = {"approve": "approved", "dismiss": "dismissed"}
    if action not in new_status:
        raise HTTPException(status_code=404, detail="Unknown action")
    if not suggestions.set_status(suggestion_id, new_status[action]):
        raise HTTPException(status_code=404, detail="No such suggestion")
    if action == "approve" and request.app.state.hardcover is not None:
        # Look the book up after replying, so approving stays instant.
        background.add_task(enrich_suggestions, suggestions, request.app.state.hardcover)
    return {"status": new_status[action]}
