"""Shared FastAPI dependencies: the app's services and the two access rules."""

from __future__ import annotations

import hmac
from typing import Annotated

from fastapi import Depends, Header, HTTPException, Request

from bookfinder.config import settings
from bookfinder.services import Services
from bookfinder.storage.reading_log import ReadingLog
from bookfinder.storage.suggestions import SuggestionStore


def get_services(request: Request) -> Services:
    return request.app.state.services


def get_reading_log(request: Request) -> ReadingLog:
    return get_services(request).reading_log


def get_suggestions(request: Request) -> SuggestionStore:
    return get_services(request).suggestions


ServicesDep = Annotated[Services, Depends(get_services)]
LogDep = Annotated[ReadingLog, Depends(get_reading_log)]
SuggestionsDep = Annotated[SuggestionStore, Depends(get_suggestions)]


def require_api_key(x_api_key: Annotated[str | None, Header()] = None) -> None:
    """Private endpoints need the key once deployed. compare_digest avoids timing leaks."""
    if settings.api_key is None:
        return
    if x_api_key is None or not hmac.compare_digest(x_api_key, settings.api_key):
        raise HTTPException(status_code=401, detail="Missing or wrong X-API-Key")


def require_public_shelf() -> None:
    """The public pages 404 when BOOKFINDER_PUBLIC_SHELF is off."""
    if not settings.public_shelf:
        raise HTTPException(status_code=404, detail="Not found")


Private = [Depends(require_api_key)]
Public = [Depends(require_public_shelf)]
