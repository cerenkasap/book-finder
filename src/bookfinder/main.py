from __future__ import annotations

import hmac
import logging
import time
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Annotated

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request, Response, UploadFile
from fastapi.responses import HTMLResponse
from pydantic import BaseModel

from bookfinder.config import settings
from bookfinder.importers import UnknownFormatError, parse_csv
from bookfinder.reading_log import (
    FinishedBook,
    FinishedBookIn,
    InMemoryReadingLog,
    PostgresReadingLog,
    ReadingLog,
    Source,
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


class ImportResponse(BaseModel):
    format: Source
    imported: int
    duplicates: int
    skipped: int


FORM_HTML = Path(__file__).with_name("static").joinpath("finished.html")


def make_reading_log() -> ReadingLog:
    if settings.database_url:
        log = PostgresReadingLog(settings.database_url)
        log.init_schema()
        return log
    logger.warning("BOOKFINDER_DATABASE_URL not set: reading log is in memory only")
    return InMemoryReadingLog()


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncGenerator[None]:
    app.state.index = SearchIndex(load_books(settings.data_path))
    app.state.reading_log = make_reading_log()
    yield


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
    "/finished/import",
    response_model=ImportResponse,
    dependencies=[Depends(require_api_key)],
)
async def import_finished(file: UploadFile, log: LogDep) -> ImportResponse:
    raw = await file.read(settings.max_import_bytes + 1)
    if len(raw) > settings.max_import_bytes:
        raise HTTPException(status_code=413, detail="CSV too large")
    try:
        source, books, skipped = parse_csv(raw.decode("utf-8"))
    except (UnicodeDecodeError, UnknownFormatError) as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    imported = sum(1 for book in books if log.add(book)[1])
    return ImportResponse(
        format=source, imported=imported, duplicates=len(books) - imported, skipped=skipped
    )
