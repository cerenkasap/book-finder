"""Friends suggest books on the public shelf; you approve or dismiss them on /me."""

from __future__ import annotations

from fastapi import APIRouter, BackgroundTasks, HTTPException, Request

from bookfinder.integrations.book_details import enrich_suggestions
from bookfinder.integrations.notify import Push, queue_push
from bookfinder.routes.deps import Private, Public, ServicesDep, SuggestionsDep
from bookfinder.storage.suggestions import Status, Suggestion, SuggestionIn

router = APIRouter(tags=["suggestions"])


def client_ip(request: Request) -> str:
    # Behind Caddy the real visitor is the first X-Forwarded-For entry. The API port
    # is not published in production, so this header can't be forged from outside.
    forwarded = request.headers.get("x-forwarded-for", "")
    return forwarded.split(",")[0].strip() or (request.client.host if request.client else "?")


@router.post("/api/suggestions", status_code=201, dependencies=Public)
def suggest_book(s: SuggestionIn, request: Request, services: ServicesDep) -> dict[str, str]:
    if s.website:  # honeypot filled: pretend it worked so bots don't adapt
        return {"status": "received"}
    if not services.suggest_limiter.allow(client_ip(request)):
        raise HTTPException(status_code=429, detail="Too many suggestions. Try again later.")
    host = request.headers.get("host", "")
    news = Push(
        title="New book suggestion",
        message=f"{s.suggested_by or 'Someone'} suggests: {s.title}"
        + (f" by {s.author}" if s.author else "")
        + (f'\n"{s.message}"' if s.message else ""),
        click=f"https://{host}/me" if "." in host else None,  # where you approve it
    )
    services.suggestions.add(s, also=lambda conn: queue_push(services.jobs, news, conn))
    return {"status": "received"}


@router.get("/suggestions", response_model=list[Suggestion], dependencies=Private)
def list_suggestions(suggestions: SuggestionsDep, status: Status = "pending") -> list[Suggestion]:
    return suggestions.by_status(status)


@router.post("/suggestions/{suggestion_id}/{action}", dependencies=Private)
def review_suggestion(
    suggestion_id: int, action: str, services: ServicesDep, background: BackgroundTasks
) -> dict[str, str]:
    new_status: dict[str, Status] = {"approve": "approved", "dismiss": "dismissed"}
    if action not in new_status:
        raise HTTPException(status_code=404, detail="Unknown action")
    if not services.suggestions.set_status(suggestion_id, new_status[action]):
        raise HTTPException(status_code=404, detail="No such suggestion")
    if action == "approve" and services.hardcover is not None:
        # Look the book up after replying, so approving stays instant.
        background.add_task(enrich_suggestions, services.suggestions, services.hardcover)
    return {"status": new_status[action]}
