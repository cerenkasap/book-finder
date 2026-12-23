"""The recommender service and the web app talking over HTTP, as they do in production."""

from collections.abc import Iterator
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from bookfinder import recommend_job
from bookfinder.agent.recommender import Pick, RunResult
from bookfinder.config import Settings, settings
from bookfinder.jobs import LocalWebApp
from bookfinder.main import app
from bookfinder.recommend_job import recommend_handler
from bookfinder.recommender_service import WebAppClient
from bookfinder.storage.job_queue import RECOMMEND, Job
from bookfinder.storage.suggestions import SuggestionIn
from bookfinder.worker import PermanentError, work_once

KEY = {"X-API-Key": "secret"}
RUN = RunResult(
    picks=[Pick(title="Circe", author="Madeline Miller", reason="Myth, retold.")],
    dropped_already_read=[], tool_calls=1, input_tokens=9, output_tokens=3, model="m",
)  # fmt: skip


@pytest.fixture
def web(monkeypatch: pytest.MonkeyPatch) -> Iterator[TestClient]:
    monkeypatch.setattr(settings, "database_url", None)
    monkeypatch.setattr(settings, "api_key", "secret")
    monkeypatch.setattr(settings, "service_key", "between-services")
    monkeypatch.setattr(settings, "recommender_service", True)
    monkeypatch.setattr(settings, "public_shelf", True)
    monkeypatch.setattr(settings, "ntfy_topic", None)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "should-not-be-used-here")
    with TestClient(app) as client:
        yield client


def as_service(web: TestClient, key: str = "between-services") -> WebAppClient:
    web.headers["X-Service-Key"] = key
    return WebAppClient(web)


def queue_of(web: TestClient) -> Any:
    return web.app.state.services.jobs  # type: ignore[attr-defined]


def test_a_job_from_the_button_to_the_shelf(
    web: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    services = web.app.state.services  # type: ignore[attr-defined]
    assert services.anthropic is None  # the web app never holds the Claude key
    web.post("/finished", json={"title": "Piranesi", "author": "Susanna Clarke"}, headers=KEY)
    services.suggestions.add(
        SuggestionIn(title="Babel", author="R. F. Kuang", suggested_by="Ada", message="hi!")
    )
    seen: list[Any] = []

    def fake_agent(client: Any, books: Any, friends: Any, catalog: Any) -> RunResult:
        seen.append((books, friends))
        return RUN

    monkeypatch.setattr(recommend_job, "recommend", fake_agent)
    job = web.post("/recommend", headers=KEY)
    assert job.status_code == 202
    handler = recommend_handler(queue_of(web), as_service(web), object(), None)  # type: ignore[arg-type]
    assert work_once(queue_of(web), RECOMMEND, handler, print)

    [(books, friends)] = seen
    assert [b.title for b in books] == ["Piranesi"]
    assert friends == [{"title": "Babel", "author": "R. F. Kuang"}]  # no name, no note
    assert web.get(f"/recommend/jobs/{job.json()['id']}", headers=KEY).json()["status"] == "done"
    assert [p["title"] for p in web.get("/api/shelf").json()["picks"]] == ["Circe"]


def test_internal_needs_the_service_key(web: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    assert web.get("/internal/recommend/inputs").status_code == 401
    assert web.get("/internal/recommend/inputs", headers=KEY).status_code == 401  # not the API key
    with pytest.raises(PermanentError):  # a wrong key won't fix itself
        as_service(web, "wrong").inputs()
    monkeypatch.setattr(settings, "service_key", None)  # not configured: closed, not open
    assert web.get("/internal/recommend/inputs", headers={"X-Service-Key": ""}).status_code == 401


def test_picks_need_a_real_job(web: TestClient) -> None:
    with pytest.raises(PermanentError, match="No such job"):
        as_service(web).deliver(999, RUN)


def test_delivering_twice_over_http_changes_nothing(web: TestClient) -> None:
    job = web.post("/recommend", headers=KEY).json()
    service = as_service(web)
    service.deliver(job["id"], RUN)
    first = web.get("/picks", headers=KEY).json()["run_at"]
    service.deliver(job["id"], RUN)
    assert web.get("/picks", headers=KEY).json()["run_at"] == first


@pytest.mark.parametrize("problem", ["refused connection", "503"])
def test_a_web_app_that_is_restarting_is_retried(web: TestClient, problem: str) -> None:
    def down(request: httpx.Request) -> httpx.Response:
        if problem == "503":
            return httpx.Response(503)
        raise httpx.ConnectError("refused")

    client = httpx.Client(base_url="http://web", transport=httpx.MockTransport(down))
    queue = queue_of(web)
    job = web.post("/recommend", headers=KEY).json()
    failed: list[Job] = []
    handler = recommend_handler(queue, WebAppClient(client), object(), None)  # type: ignore[arg-type]
    work_once(queue, RECOMMEND, handler, failed.append)
    assert queue.get(job["id"]).status == "waiting" and not failed


def test_health_shows_when_nobody_takes_the_jobs(
    web: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert web.get("/health/jobs").json() == {"status": "ok"}
    monkeypatch.setattr(queue_of(web), "overdue", lambda kind, by: kind == RECOMMEND)
    stuck = web.get("/health/jobs")
    assert stuck.status_code == 503 and stuck.json() == {"status": "stuck"}
    assert web.get("/health").status_code == 200  # the site itself is fine
    monkeypatch.setattr(settings, "recommender_service", False)
    assert web.get("/health/jobs").status_code == 200  # recommender off: nothing is stuck


def test_no_claude_key_means_the_button_says_so(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BOOKFINDER_RECOMMENDER_SERVICE", "")  # what docker-compose.yml sends
    assert Settings(_env_file=None).recommender_service is False  # type: ignore[call-arg]


def test_local_and_http_give_the_same_inputs(web: TestClient) -> None:
    web.post("/finished", json={"title": "Dune", "author": "Frank Herbert"}, headers=KEY)
    local = LocalWebApp(web.app.state.services)  # type: ignore[attr-defined]
    assert as_service(web).inputs() == local.inputs()
