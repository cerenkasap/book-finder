"""Claude's latest picks on /me, with my 👍/👎 on each."""

from __future__ import annotations

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from bookfinder.routes.deps import Private, ServicesDep
from bookfinder.services import RECOMMEND
from bookfinder.storage.feedback import FeedbackSummary, Vote
from bookfinder.storage.job_queue import REPLACED

router = APIRouter(tags=["recommender"])


class RatedPick(BaseModel):
    title: str
    author: str
    reason: str
    vote: Vote | None


class MyPicks(BaseModel):
    run_at: str | None
    model: str | None
    picks: list[RatedPick]
    feedback: FeedbackSummary  # across every run so far
    by_model: dict[str, FeedbackSummary]
    last_error: str | None  # why the latest run was given up on, if it was


class VoteIn(BaseModel):
    title: str
    vote: Vote | None  # null takes the vote back


@router.get("/picks", response_model=MyPicks, dependencies=Private)
def my_picks(services: ServicesDep) -> MyPicks:
    saved = services.picks.latest()
    votes = services.feedback.votes(saved.run_at) if saved else {}
    job = services.jobs.latest(RECOMMEND)
    failed = job is not None and job.status == "failed" and job.error != REPLACED
    return MyPicks(
        run_at=saved.run_at.isoformat() if saved else None,
        model=saved.run.model if saved and saved.run else None,
        picks=[
            RatedPick(title=p.title, author=p.author, reason=p.reason, vote=votes.get(p.title))
            for p in (saved.picks if saved else [])
        ],
        feedback=services.feedback.summary(),
        by_model=services.feedback.by_model(),
        last_error=job.error if job and failed else None,
    )


@router.put("/picks/feedback", response_model=FeedbackSummary, dependencies=Private)
def vote_on_pick(body: VoteIn, services: ServicesDep) -> FeedbackSummary:
    """Votes only count for the current picks, so each one is tied to a real run."""
    saved = services.picks.latest()
    pick = next((p for p in saved.picks if p.title == body.title), None) if saved else None
    if saved is None or pick is None:
        raise HTTPException(status_code=404, detail="Not one of the current picks")
    model = saved.run.model if saved.run else None
    services.feedback.set_vote(saved.run_at, pick.title, pick.author, model, body.vote)
    return services.feedback.summary()
