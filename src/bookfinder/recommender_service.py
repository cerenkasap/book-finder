"""The recommender service: takes "recommend" jobs from the queue and runs the Claude agent.

    python -m bookfinder.recommender_service

It has its own container, and only what it needs: a database login that can use the jobs
table and nothing else, and a key for the web app's two /internal endpoints. It can't read
the books table, so the web app stays free to change it.
"""

from __future__ import annotations

import logging
import os
import signal
import threading

import anthropic
import httpx

from bookfinder.agent.recommender import RunResult
from bookfinder.config import settings
from bookfinder.integrations.hardcover import HardcoverClient
from bookfinder.recommend_job import RecommendInputs, recommend_handler, tell_me_it_failed
from bookfinder.storage.job_queue import RECOMMEND, PostgresJobQueue
from bookfinder.worker import PermanentError, work_forever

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
        res = self._checked(self.http.get("/internal/recommend/inputs"))
        return RecommendInputs.model_validate_json(res.content)

    def deliver(self, job_id: int, result: RunResult) -> None:
        self._checked(
            self.http.put(f"/internal/picks/{job_id}", json=result.model_dump(mode="json"))
        )


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    stop = threading.Event()
    # On a deploy Docker sends SIGTERM: finish the job in hand, then leave. Nothing is paid twice.
    signal.signal(signal.SIGTERM, lambda *_: stop.set())
    signal.signal(signal.SIGINT, lambda *_: stop.set())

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
    logger.info("waiting for jobs")
    work_forever(queue, RECOMMEND, handler, tell_me_it_failed, stop)
    logger.info("stopped")


if __name__ == "__main__":
    main()
