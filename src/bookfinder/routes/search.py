"""Vibe search over the sample catalog, plus the health checks."""

from __future__ import annotations

from datetime import timedelta

from fastapi import APIRouter, Query, Request, Response
from pydantic import BaseModel

from bookfinder.config import settings
from bookfinder.routes.deps import ServicesDep, get_services
from bookfinder.search import Book
from bookfinder.storage.job_queue import NOTIFY, RECOMMEND

router = APIRouter(tags=["search"])

OVERDUE = timedelta(minutes=15)


class SearchHit(BaseModel):
    book: Book
    score: int


class SearchResponse(BaseModel):
    query: str
    results: list[SearchHit]


# async: answered on the main loop, so it works even when every worker thread is busy or stuck.
@router.get("/health")
async def health() -> dict[str, str]:
    return {"status": "ok"}


@router.get("/health/jobs")
def jobs_health(services: ServicesDep, response: Response) -> dict[str, str]:
    """503 when work is due but nobody takes it, e.g. the recommender or the notifier is down.

    The website looks fine without them, so /health alone would never show this.
    """
    kinds = [NOTIFY] + ([RECOMMEND] if services.recommender_on else [])
    if any(services.jobs.overdue(kind, OVERDUE) for kind in kinds):
        response.status_code = 503
        return {"status": "stuck"}
    return {"status": "ok"}


# async for the same reason. It only reads a small index in memory, so it never blocks.
@router.get("/search", response_model=SearchResponse)
async def search(
    request: Request,
    q: str = Query(min_length=1, max_length=200),
    k: int = Query(default=settings.default_k, ge=1, le=20),
) -> SearchResponse:
    hits = [SearchHit(book=b, score=s) for b, s in get_services(request).index.search(q, k)]
    return SearchResponse(query=q, results=hits)
