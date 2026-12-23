"""Phone notifications: queued with the news they are about, sent by a separate worker."""

import json
import os
from collections.abc import Iterator
from datetime import UTC, datetime
from typing import Any

import httpx
import psycopg
import pytest
from fastapi.testclient import TestClient

from bookfinder.agent.recommender import Pick, RunResult
from bookfinder.config import settings
from bookfinder.integrations import notify
from bookfinder.integrations.notify import Push, log_undelivered, queue_push, send_push
from bookfinder.jobs import LocalWebApp
from bookfinder.main import app
from bookfinder.storage.job_queue import NOTIFY, InMemoryJobQueue, Job, PostgresJobQueue
from bookfinder.storage.picks import PostgresPickStore
from bookfinder.storage.reading_log import PostgresReadingLog
from bookfinder.storage.suggestions import PostgresSuggestionStore, SuggestionIn
from bookfinder.worker import work_once

URL = os.environ.get("BOOKFINDER_TEST_DATABASE_URL")
PAST = datetime(2020, 1, 1, tzinfo=UTC)
PICK = Pick(title="Circe", author="Madeline Miller", reason="Myth, retold.")
RUN = RunResult(picks=[PICK], dropped_already_read=[], tool_calls=1, input_tokens=9,
                output_tokens=3, model="m")  # fmt: skip


class FakeNtfy:
    """Stands in for ntfy.sh: keeps what it was sent, and answers as told."""

    def __init__(self) -> None:
        self.sent: list[dict[str, Any]] = []
        self.answers: list[int] = []  # one status per request, then 200s

    def post(self, url: str, json: dict[str, Any], timeout: float) -> httpx.Response:
        self.sent.append(json)
        status = self.answers.pop(0) if self.answers else 200
        return httpx.Response(status, request=httpx.Request("POST", url))


@pytest.fixture
def ntfy(monkeypatch: pytest.MonkeyPatch) -> FakeNtfy:
    fake = FakeNtfy()
    monkeypatch.setattr(notify.httpx, "post", fake.post)
    monkeypatch.setattr(settings, "ntfy_topic", "my-topic")
    return fake


@pytest.fixture
def web(monkeypatch: pytest.MonkeyPatch) -> Iterator[TestClient]:
    monkeypatch.setattr(settings, "database_url", None)
    monkeypatch.setattr(settings, "public_shelf", True)
    monkeypatch.setattr(settings, "notifier_service", True)  # no worker inside the web app
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    with TestClient(app) as client:
        yield client


def deliver(queue: Any) -> bool:
    return work_once(queue, NOTIFY, send_push, log_undelivered)


def make_due(queue: InMemoryJobQueue, job_id: int) -> None:
    queue._jobs[job_id] = queue._jobs[job_id].model_copy(update={"run_at": PAST})


def test_a_suggestion_reaches_the_phone(web: TestClient, ntfy: FakeNtfy) -> None:
    body = {"title": "Babel", "author": "R. F. Kuang", "suggested_by": "Ada", "message": "Read it!"}
    res = web.post("/api/suggestions", json=body, headers={"host": "books.example.com"})
    assert res.status_code == 201
    assert ntfy.sent == []  # the visitor didn't wait for ntfy
    queue = web.app.state.services.jobs  # type: ignore[attr-defined]
    assert deliver(queue) and not deliver(queue)
    [push] = ntfy.sent
    assert push["topic"] == "my-topic" and push["title"] == "New book suggestion"
    assert push["message"] == 'Ada suggests: Babel by R. F. Kuang\n"Read it!"'
    assert push["click"] == "https://books.example.com/me"


def test_a_honeypot_suggestion_sends_nothing(web: TestClient, ntfy: FakeNtfy) -> None:
    web.post("/api/suggestions", json={"title": "Spam", "website": "http://spam.example"})
    assert not deliver(web.app.state.services.jobs)  # type: ignore[attr-defined]


def test_new_picks_notify_once_however_often_they_are_delivered(
    web: TestClient, ntfy: FakeNtfy
) -> None:
    services = web.app.state.services  # type: ignore[attr-defined]
    for _ in range(2):
        LocalWebApp(services).deliver(7, RUN)
    assert deliver(services.jobs) and not deliver(services.jobs)
    assert ntfy.sent[0]["title"] == "New picks for you 📚"
    assert ntfy.sent[0]["message"] == "Circe by Madeline Miller"
    LocalWebApp(services).deliver(8, RUN.model_copy(update={"picks": []}))
    assert not deliver(services.jobs)  # nothing new to say


def test_an_ntfy_outage_is_waited_out(ntfy: FakeNtfy) -> None:
    """Before, a push that failed once was lost."""
    queue = InMemoryJobQueue()
    queue_push(queue, Push(title="Hi", message="there"))
    ntfy.answers = [503, 429, 500, 502]
    for _ in range(5):
        deliver(queue)
        make_due(queue, 1)
    job = queue.get(1)
    assert job is not None and job.status == "done" and job.attempts == 5
    # Every try had the same id, so ntfy shows one notification even if several got through.
    assert {p["sequence_id"] for p in ntfy.sent} == {"bookfinder-1"}


def test_a_refused_push_is_not_repeated(ntfy: FakeNtfy) -> None:
    queue = InMemoryJobQueue()
    queue_push(queue, Push(title="Hi", message="there"))
    ntfy.answers = [403]
    deliver(queue)
    job = queue.get(1)
    assert job is not None and job.status == "failed" and len(ntfy.sent) == 1


def test_no_topic_means_no_push(ntfy: FakeNtfy, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "ntfy_topic", None)
    queue = InMemoryJobQueue()
    queue_push(queue, Push(title="Hi", message="there"))
    assert deliver(queue) and ntfy.sent == []


@pytest.mark.skipif(URL is None, reason="BOOKFINDER_TEST_DATABASE_URL not set")
def test_news_and_its_notification_are_saved_together_or_not_at_all() -> None:
    assert URL is not None
    PostgresReadingLog(URL).init_schema()
    with psycopg.connect(URL) as conn:
        conn.execute("TRUNCATE jobs, suggestions, picks, pick_runs")
    queue, news = PostgresJobQueue(URL), Push(title="Hi", message="there")
    suggestions, picks = PostgresSuggestionStore(URL), PostgresPickStore(URL)

    def queue_then_crash(conn: Any) -> None:
        queue_push(queue, news, conn)
        raise RuntimeError("crash")

    with pytest.raises(RuntimeError):
        suggestions.add(SuggestionIn(title="Babel"), also=queue_then_crash)
    with pytest.raises(RuntimeError):
        picks.replace([PICK], RUN, job_id=1, also=queue_then_crash)
    assert suggestions.by_status("pending") == [] and picks.latest() is None
    assert queue.claim(NOTIFY) is None

    picks.replace([PICK], RUN, job_id=1, also=lambda conn: queue_push(queue, news, conn))
    picks.replace([PICK], RUN, job_id=1, also=lambda conn: queue_push(queue, news, conn))
    job: Job | None = queue.claim(NOTIFY)
    assert job is not None and job.payload == json.loads(news.model_dump_json())
    assert queue.claim(NOTIFY) is None  # the repeat added nothing
