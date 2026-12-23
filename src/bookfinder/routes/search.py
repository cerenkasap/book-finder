"""Vibe search over the sample catalog, plus the health checks."""

from __future__ import annotations

from datetime import timedelta

from fastapi import APIRouter, Query, Response
from pydantic import BaseModel

from bookfinder.config import settings
from bookfinder.routes.deps import ServicesDep
from bookfinder.search import Book

router = APIRouter(tags=["search"])

OVERDUE = timedelta(minutes=15)


class SearchHit(BaseModel):
    book: Book
    score: int


class SearchResponse(BaseModel):
    query: str
    results: list[SearchHit]


@router.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok"}


@router.get("/health/jobs")
def jobs_health(services: ServicesDep, response: Response) -> dict[str, str]:
    """503 when work is due but nobody takes it, e.g. the recommender service is down.

    The website looks fine without the recommender, so /health alone would never show this.
    """
    if services.recommender_on and services.jobs.overdue(OVERDUE):
        response.status_code = 503
        return {"status": "stuck"}
    return {"status": "ok"}


@router.get("/search", response_model=SearchResponse)
def search(
    services: ServicesDep,
    q: str = Query(min_length=1, max_length=200),
    k: int = Query(default=settings.default_k, ge=1, le=20),
) -> SearchResponse:
    hits = [SearchHit(book=b, score=s) for b, s in services.index.search(q, k)]
    return SearchResponse(query=q, results=hits)
