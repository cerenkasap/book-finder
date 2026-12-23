"""The public shelf page and its JSON."""

from __future__ import annotations

from html import escape
from pathlib import Path

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from bookfinder.config import settings
from bookfinder.routes.deps import LogDep, Public, ServicesDep
from bookfinder.shelf import ShelfResponse, build_shelf, library_title, public_cover

router = APIRouter(tags=["public shelf"])

SHELF_HTML = Path(__file__).parent.parent / "static" / "shelf.html"


@router.get("/", include_in_schema=False)
def home() -> RedirectResponse:
    """Visitors land on the public shelf; your private page lives at /me."""
    return RedirectResponse("/shelf" if settings.public_shelf else "/me")


@router.get("/api/shelf", response_model=ShelfResponse, dependencies=Public)
def shelf_data(services: ServicesDep) -> ShelfResponse:
    return build_shelf(
        services.reading_log, services.suggestions, services.picks, services.feedback
    )


@router.get("/shelf", response_class=HTMLResponse, include_in_schema=False, dependencies=Public)
def shelf_page(request: Request, log: LogDep) -> str:
    """Fill the share-preview tags server side: link previews don't run JavaScript."""
    books = log.recent(1000)
    description = f"{len(books)} books read. Have a look, and suggest what to read next."
    image = next((c for c in (public_cover(b) for b in books) if c), "")
    html = SHELF_HTML.read_text()
    for key, value in {
        "{{TITLE}}": library_title(settings.owner_name),
        "{{DESCRIPTION}}": description,
        "{{IMAGE}}": image.replace("?default=false", ""),
        "{{URL}}": str(request.url),
    }.items():
        html = html.replace(key, escape(value, quote=True))
    return html
