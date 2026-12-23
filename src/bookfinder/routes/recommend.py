"""Ask the recommender for new picks (it also runs by itself after a new book).

The run takes a minute or two, so the request only queues a job and returns at once.
The page then asks how the job is going.
"""

from __future__ import annotations

from datetime import datetime

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from bookfinder import tracing
from bookfinder.routes.deps import Private, ServicesDep
from bookfinder.storage.job_queue import RECOMMEND, Job, JobStatus

router = APIRouter(tags=["recommender"])


class JobView(BaseModel):
    id: int
    status: JobStatus
    attempts: int
    run_at: datetime
    error: str | None
    picks: list[str]  # titles, once Claude has answered
    trace_id: str | None  # search for this in Jaeger

    @classmethod
    def of(cls, job: Job) -> JobView:
        picks = (job.result or {}).get("picks", [])
        return cls(id=job.id, status=job.status, attempts=job.attempts, run_at=job.run_at,
                   error=job.error, picks=[p["title"] for p in picks],
                   trace_id=tracing.trace_id(job.trace))  # fmt: skip


@router.post("/recommend", response_model=JobView, status_code=202, dependencies=Private)
def recommend_now(services: ServicesDep) -> JobView:
    """Joins the run in progress, if there is one, so pressing twice never pays twice."""
    if not services.recommender_on:
        raise HTTPException(status_code=503, detail="Set ANTHROPIC_API_KEY to enable picks")
    running = services.jobs.active(RECOMMEND)
    return JobView.of(running or services.jobs.enqueue(RECOMMEND, dedupe_key=RECOMMEND))


@router.get("/recommend/jobs/{job_id}", response_model=JobView, dependencies=Private)
def job_status(job_id: int, services: ServicesDep) -> JobView:
    job = services.jobs.get(job_id)
    if job is None or job.kind != RECOMMEND:
        raise HTTPException(status_code=404, detail="No such job")
    return JobView.of(job)
