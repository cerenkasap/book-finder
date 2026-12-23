"""The private side: your /me page, logging finished books and Hardcover sync."""

from __future__ import annotations

import logging
from pathlib import Path

from fastapi import APIRouter, HTTPException, Query, Response
from fastapi.responses import HTMLResponse
from pydantic import BaseModel

from bookfinder.integrations.hardcover import HardcoverError, SyncResult
from bookfinder.jobs import run_sync
from bookfinder.routes.deps import LogDep, Private, ServicesDep
from bookfinder.services import SyncStatus
from bookfinder.storage.reading_log import FinishedBook, FinishedBookIn

logger = logging.getLogger("bookfinder")
router = APIRouter(tags=["reading log"])

ME_HTML = Path(__file__).parent.parent / "static" / "me.html"


class FinishedResponse(BaseModel):
    book: FinishedBook
    created: bool


@router.get("/me", response_class=HTMLResponse, include_in_schema=False)
def me_page() -> str:
    return ME_HTML.read_text()


@router.post("/finished", response_model=FinishedResponse, status_code=201, dependencies=Private)
def add_finished(book: FinishedBookIn, log: LogDep, response: Response) -> FinishedResponse:
    row, created = log.add(book)
    if not created:
        response.status_code = 200
    return FinishedResponse(book=row, created=created)


# Reading history is personal, so reads need the key too once one is set.
@router.get("/finished", response_model=list[FinishedBook], dependencies=Private)
def list_finished(log: LogDep, limit: int = Query(default=50, ge=1, le=1000)) -> list[FinishedBook]:
    return log.recent(limit)


@router.post("/sync/hardcover", response_model=SyncResult, dependencies=Private)
def sync_hardcover(services: ServicesDep, full: bool = False) -> SyncResult:
    """full=true re-reads your whole Hardcover history instead of only changes."""
    if services.hardcover is None:
        raise HTTPException(status_code=503, detail="Set BOOKFINDER_HARDCOVER_TOKEN to enable sync")
    try:
        return run_sync(
            services.hardcover,
            services.reading_log,
            services.sync_status,
            full=full,
            suggestions=services.suggestions,
        )
    except HardcoverError as exc:
        logger.warning("hardcover sync failed: %s", exc)
        raise HTTPException(status_code=502, detail=str(exc)) from exc


@router.get("/sync/status", response_model=SyncStatus, dependencies=Private)
def sync_status(services: ServicesDep) -> SyncStatus:
    return services.sync_status
