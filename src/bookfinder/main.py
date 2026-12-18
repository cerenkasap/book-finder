from __future__ import annotations

import asyncio
import hmac
import logging
import time
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from html import escape
from pathlib import Path
from typing import Annotated

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request, Response
from fastapi.responses import HTMLResponse
from pydantic import BaseModel

from bookfinder.blog import (
    BlogSyncResult,
    InMemoryQuoteStore,
    PostgresQuoteStore,
    QuoteStore,
    normalize_title,
    sync_blog,
)
from bookfinder.config import settings
from bookfinder.hardcover import (
    HardcoverClient,
    HardcoverError,
    SyncResult,
    ping_heartbeat,
    sync,
)
from bookfinder.notify import push
from bookfinder.reading_log import (
    FinishedBook,
    FinishedBookIn,
    InMemoryReadingLog,
    PostgresReadingLog,
    ReadingLog,
)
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
    client: HardcoverClient, log: ReadingLog, status: SyncStatus, *, full: bool = False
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
    return result


async def sync_forever(
    client: HardcoverClient, log: ReadingLog, status: SyncStatus, minutes: int
) -> None:
    """Background loop. sync() is blocking I/O, so it runs in a worker thread."""
    while True:
        try:
            await asyncio.to_thread(run_sync, client, log, status)
        except Exception:  # keep the loop alive; the next run retries
            logger.exception("hardcover sync failed")
        await asyncio.sleep(minutes * 60)


async def blog_forever(store: QuoteStore, url: str) -> None:
    """Quotes change rarely and the pages are large, so this runs twice a day."""
    while True:
        try:
            await asyncio.to_thread(sync_blog, url, store)
        except Exception:
            logger.exception("blog sync failed")
        await asyncio.sleep(settings.blog_sync_hours * 3600)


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
    app.state.quotes = (
        PostgresQuoteStore(settings.database_url) if settings.database_url else InMemoryQuoteStore()
    )
    blog_task = None
    if settings.blog_url:
        blog_task = asyncio.create_task(blog_forever(app.state.quotes, settings.blog_url))
    app.state.hardcover = make_hardcover_client()
    auto = settings.hardcover_sync_minutes if app.state.hardcover else None
    app.state.sync_status = SyncStatus(enabled=app.state.hardcover is not None, auto_minutes=auto)
    task = None
    if app.state.hardcover and auto:
        task = asyncio.create_task(
            sync_forever(app.state.hardcover, app.state.reading_log, app.state.sync_status, auto)
        )
    yield
    for t in (task, blog_task):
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


@app.get("/", response_class=HTMLResponse, include_in_schema=False)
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
        return run_sync(client, log, request.app.state.sync_status, full=full)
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
    quote: str | None = None


class PublicQuote(BaseModel):
    text: str
    book_title: str
    author: str
    year: int


class PublicSuggestion(BaseModel):
    title: str
    author: str | None
    suggested_by: str | None


class ShelfResponse(BaseModel):
    owner: str
    books: list[PublicBook]
    genres: list[str]
    quotes: list[PublicQuote]
    suggestions: list[PublicSuggestion]


def public_cover(book: FinishedBook) -> str | None:
    # Open Library covers on the public page; Hardcover asks public sites using its
    # user-uploaded images to run their own takedown process.
    if book.isbn:
        return f"https://covers.openlibrary.org/b/isbn/{book.isbn}-L.jpg?default=false"
    return None


def require_public_shelf() -> None:
    if not settings.public_shelf:
        raise HTTPException(status_code=404, detail="Not found")


def get_suggestions(request: Request) -> SuggestionStore:
    return request.app.state.suggestions


SuggestionsDep = Annotated[SuggestionStore, Depends(get_suggestions)]


def build_shelf(log: ReadingLog, suggestions: SuggestionStore, quotes: QuoteStore) -> ShelfResponse:
    books = log.recent(1000)
    all_quotes = quotes.all()
    # Match blog quotes to logged books by normalized title: dict lookup, O(books + quotes).
    quote_for = {normalize_title(q.book_title): q.text for q in reversed(all_quotes)}
    counts: dict[str, int] = {}
    for b in books:
        for g in b.genres:
            counts[g] = counts.get(g, 0) + 1
    return ShelfResponse(
        owner=settings.owner_name,
        books=[
            PublicBook(
                title=b.title,
                author=b.author,
                finished_on=b.finished_on.isoformat(),
                rating=b.rating if settings.public_ratings else None,
                cover_url=public_cover(b),
                genres=b.genres,
                description=b.description,
                quote=quote_for.get(normalize_title(b.title)),
            )
            for b in books
        ],
        quotes=[
            PublicQuote(text=q.text, book_title=q.book_title, author=q.author, year=q.year)
            for q in all_quotes
        ],
        genres=sorted(counts, key=lambda g: (-counts[g], g))[:12],
        suggestions=[
            PublicSuggestion(title=s.title, author=s.author, suggested_by=s.suggested_by)
            for s in suggestions.by_status("approved", limit=50)
        ],
    )


@app.get("/api/shelf", response_model=ShelfResponse, dependencies=[Depends(require_public_shelf)])
def shelf_data(log: LogDep, suggestions: SuggestionsDep, request: Request) -> ShelfResponse:
    return build_shelf(log, suggestions, request.app.state.quotes)


@app.post("/sync/blog", response_model=BlogSyncResult, dependencies=[Depends(require_api_key)])
def sync_blog_now(request: Request) -> BlogSyncResult:
    if not settings.blog_url:
        raise HTTPException(status_code=503, detail="Set BOOKFINDER_BLOG_URL to import quotes")
    try:
        return sync_blog(settings.blog_url, request.app.state.quotes)
    except Exception as exc:
        logger.warning("blog sync failed: %s", exc)
        raise HTTPException(status_code=502, detail=f"Blog import failed: {exc}") from exc


@app.get(
    "/shelf",
    response_class=HTMLResponse,
    include_in_schema=False,
    dependencies=[Depends(require_public_shelf)],
)
def shelf_page(request: Request, log: LogDep) -> str:
    """Fill the share-preview tags server side: link previews don't run JavaScript."""
    books = log.recent(1000)
    title = f"{settings.owner_name}'s library"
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
        click=f"https://{host}/" if "." in host else None,
    )
    return {"status": "received"}


@app.get("/suggestions", response_model=list[Suggestion], dependencies=[Depends(require_api_key)])
def list_suggestions(suggestions: SuggestionsDep, status: Status = "pending") -> list[Suggestion]:
    return suggestions.by_status(status)


@app.post("/suggestions/{suggestion_id}/{action}", dependencies=[Depends(require_api_key)])
def review_suggestion(
    suggestion_id: int, action: str, suggestions: SuggestionsDep
) -> dict[str, str]:
    new_status: dict[str, Status] = {"approve": "approved", "dismiss": "dismissed"}
    if action not in new_status:
        raise HTTPException(status_code=404, detail="Unknown action")
    if not suggestions.set_status(suggestion_id, new_status[action]):
        raise HTTPException(status_code=404, detail="No such suggestion")
    return {"status": new_status[action]}
