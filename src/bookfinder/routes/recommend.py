"""Run the recommender agent on demand (it also runs by itself after a new book)."""

from __future__ import annotations

import anthropic
from fastapi import APIRouter, HTTPException

from bookfinder.agent.recommender import RunResult
from bookfinder.jobs import run_recommender
from bookfinder.routes.deps import Private, ServicesDep

router = APIRouter(tags=["recommender"])


@router.post("/recommend", response_model=RunResult, dependencies=Private)
def recommend_now(services: ServicesDep) -> RunResult:
    if services.anthropic is None:
        raise HTTPException(status_code=503, detail="Set ANTHROPIC_API_KEY to enable picks")
    try:
        return run_recommender(services)
    except anthropic.APIStatusError as exc:
        raise HTTPException(status_code=502, detail=f"Claude API error: {exc.message}") from exc
    except anthropic.APIConnectionError as exc:
        raise HTTPException(status_code=502, detail="Couldn't reach the Claude API") from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
