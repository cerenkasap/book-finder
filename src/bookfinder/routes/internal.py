"""For the recommender service only: what the agent may read, and where its picks go.

Closed unless BOOKFINDER_SERVICE_KEY is set, and Caddy doesn't let /internal through from the
internet either.
"""

from __future__ import annotations

import hmac
from typing import Annotated

from fastapi import APIRouter, Depends, Header, HTTPException

from bookfinder.agent.recommender import RunResult
from bookfinder.config import settings
from bookfinder.jobs import LocalWebApp
from bookfinder.recommend_job import RecommendInputs
from bookfinder.routes.deps import ServicesDep
from bookfinder.storage.job_queue import RECOMMEND


def require_service_key(x_service_key: Annotated[str | None, Header()] = None) -> None:
    """Unlike the API key, no key set means closed, not open."""
    expected = settings.service_key
    if not expected or not hmac.compare_digest((x_service_key or "").encode(), expected.encode()):
        raise HTTPException(status_code=401, detail="Missing or wrong X-Service-Key")


router = APIRouter(
    prefix="/internal", dependencies=[Depends(require_service_key)], include_in_schema=False
)


@router.get("/recommend/inputs", response_model=RecommendInputs)
def recommend_inputs(services: ServicesDep) -> RecommendInputs:
    return LocalWebApp(services).inputs()


@router.put("/picks/{job_id}", status_code=204)
def save_picks(job_id: int, result: RunResult, services: ServicesDep) -> None:
    """Named after the job, so sending the same picks twice changes nothing."""
    job = services.jobs.get(job_id)
    if job is None or job.kind != RECOMMEND:
        raise HTTPException(status_code=404, detail="No such job")
    LocalWebApp(services).deliver(job_id, result)
