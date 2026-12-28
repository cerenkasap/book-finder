"""The recommender service: takes "recommend" jobs from the queue and runs the Claude agent.

    python -m bookfinder.recommender_service

It has its own container, and only what it needs: a database login that can use the jobs
table and nothing else, and a key for the web app's two /internal endpoints. It can't read
the books table, so the web app stays free to change it.
"""

from __future__ import annotations

import logging
import os
from functools import partial

import anthropic
import httpx

from bookfinder import tracing
from bookfinder.agent.recommender import RunResult
from bookfinder.config import settings
from bookfinder.integrations.hardcover import HardcoverClient
from bookfinder.recommend_job import RecommendInputs, recommend_handler, tell_me_it_failed
from bookfinder.storage.job_queue import RECOMMEND, PostgresJobQueue
from bookfinder.worker import PermanentError, stop_on_sigterm, work_forever

logger = logging.getLogger("bookfinder.recommender_service")


class WebAppClient:
    """The web app over HTTP. Errors that can pass (it's restarting) are left to the retry."""

    def __init__(self, http: httpx.Client) -> None:
        self.http = http

    def _checked(self, res: httpx.Response) -> httpx.Response:
        if 400 <= res.status_code < 500:  # it understood us and said no: asking again won't help
            raise PermanentError(f"The web app refused: {res.status_code} {res.text[:200]}")
        return res.raise_for_status()

    def inputs(self) -> RecommendInputs:
        res = self._checked(self.http.get("/internal/recommend/inputs", headers=tracing.headers()))
        return RecommendInputs.model_validate_json(res.content)

    def deliver(self, job_id: int, result: RunResult) -> None:
        self._checked(
            self.http.put(
                f"/internal/picks/{job_id}",
                json=result.model_dump(mode="json"),
                headers=tracing.headers(),
            )
        )


def main() -> None:
    stop = stop_on_sigterm()
    tracing.setup("recommender")
    if not os.environ.get("ANTHROPIC_API_KEY"):
        logger.warning("ANTHROPIC_API_KEY is not set: the recommender is off")
        stop.wait()  # idle, so Docker doesn't restart it in a loop
        return
    if not settings.database_url or not settings.service_key:
        raise SystemExit("Set BOOKFINDER_DATABASE_URL and BOOKFINDER_SERVICE_KEY")

    queue = PostgresJobQueue(settings.database_url)
    web = WebAppClient(
        httpx.Client(
            base_url=settings.web_url,
            headers={"X-Service-Key": settings.service_key},
            timeout=30,
        )
    )
    catalog = HardcoverClient(settings.hardcover_token) if settings.hardcover_token else None
    handler = recommend_handler(queue, web, anthropic.Anthropic(), catalog)
    work_forever(queue, RECOMMEND, handler, partial(tell_me_it_failed, queue), stop)


if __name__ == "__main__":
    main()
