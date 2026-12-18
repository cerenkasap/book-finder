from __future__ import annotations

import asyncio
import hmac
import logging
import time
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Annotated

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request, Response
from fastapi.responses import HTMLResponse
from pydantic import BaseModel

from bookfinder.config import settings
from bookfinder.hardcover import (
    HardcoverClient,
    HardcoverError,
    SyncResult,
    ping_heartbeat,
    sync,
)
from bookfinder.reading_log import (
    FinishedBook,
    FinishedBookIn,
    InMemoryReadingLog,
    PostgresReadingLog,
    ReadingLog,
)
from bookfinder.search import Book, SearchIndex, load_books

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


async def sync_forever(client: HardcoverClient, log: ReadingLog, minutes: int) -> None:
    """Background loop. sync() is blocking I/O, so it runs in a worker thread."""
    while True:
        try:
            result = await asyncio.to_thread(sync, client, log)
            await asyncio.to_thread(ping_heartbeat, settings.heartbeat_url, result)
        except Exception:  # keep the loop alive; the next run retries
            logger.exception("hardcover sync failed")
        await asyncio.sleep(minutes * 60)


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncGenerator[None]:
    app.state.index = SearchIndex(load_books(settings.data_path))
    app.state.reading_log = make_reading_log()
    app.state.hardcover = make_hardcover_client()
    task = None
    if app.state.hardcover and settings.hardcover_sync_minutes:
        task = asyncio.create_task(
            sync_forever(
                app.state.hardcover, app.state.reading_log, settings.hardcover_sync_minutes
            )
        )
    yield
    if task:
        task.cancel()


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


@app.get("/finished", response_model=list[FinishedBook])
def list_finished(log: LogDep, limit: int = Query(default=50, ge=1, le=500)) -> list[FinishedBook]:
    return log.recent(limit)


@app.post(
    "/sync/hardcover",
    response_model=SyncResult,
    dependencies=[Depends(require_api_key)],
)
def sync_hardcover(request: Request, log: LogDep) -> SyncResult:
    client: HardcoverClient | None = request.app.state.hardcover
    if client is None:
        raise HTTPException(status_code=503, detail="Set BOOKFINDER_HARDCOVER_TOKEN to enable sync")
    try:
        result = sync(client, log)
    except HardcoverError as exc:
        logger.warning("hardcover sync failed: %s", exc)
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    ping_heartbeat(settings.heartbeat_url, result)
    return result
