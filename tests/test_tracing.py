"""One trace follows a request through the web app, the recommender and the notifier."""

import os
from collections.abc import Iterator
from typing import Any

import psycopg
import pytest
from fastapi.testclient import TestClient
from opentelemetry import trace
from opentelemetry.sdk.trace import ReadableSpan, TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import StatusCode

from bookfinder import recommend_job, tracing
from bookfinder.agent.recommender import Pick, RunResult, build_tools
from bookfinder.config import settings
from bookfinder.main import app
from bookfinder.recommend_job import recommend_handler
from bookfinder.recommender_service import WebAppClient
from bookfinder.storage.job_queue import NOTIFY, RECOMMEND, InMemoryJobQueue, PostgresJobQueue
from bookfinder.storage.reading_log import PostgresReadingLog
from bookfinder.worker import work_once

URL = os.environ.get("BOOKFINDER_TEST_DATABASE_URL")
KEY = {"X-API-Key": "secret"}
RUN = RunResult(
    picks=[Pick(title="Circe", author="Madeline Miller", reason="Myth, retold.")],
    dropped_already_read=[], tool_calls=1, input_tokens=9, output_tokens=3, model="m",
)  # fmt: skip


@pytest.fixture
def spans(monkeypatch: pytest.MonkeyPatch) -> InMemorySpanExporter:
    """Collects finished spans here instead of sending them to Jaeger."""
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    monkeypatch.setattr(trace, "get_tracer_provider", lambda: provider)
    monkeypatch.setattr(tracing.tracer, "_real_tracer", provider.get_tracer("test"))
    return exporter


@pytest.fixture
def web(monkeypatch: pytest.MonkeyPatch) -> Iterator[TestClient]:
    monkeypatch.setattr(settings, "database_url", None)
    monkeypatch.setattr(settings, "api_key", "secret")
    monkeypatch.setattr(settings, "service_key", "between-services")
    monkeypatch.setattr(settings, "recommender_service", True)
    monkeypatch.setattr(settings, "notifier_service", True)
    monkeypatch.setattr(settings, "public_shelf", True)
    monkeypatch.setattr(settings, "ntfy_topic", "my-topic")
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    with TestClient(app) as client:
        yield client


def ids(spans: tuple[ReadableSpan, ...]) -> set[int]:
    return {s.context.trace_id for s in spans if s.context}


def test_one_trace_from_a_new_book_to_the_phone(
    web: TestClient, spans: InMemorySpanExporter, monkeypatch: pytest.MonkeyPatch
) -> None:
    web.post("/finished", json={"title": "Piranesi", "author": "Susanna Clarke"}, headers=KEY)
    monkeypatch.setattr(recommend_job, "recommend", lambda *a: RUN)
    queue: Any = web.app.state.services.jobs  # type: ignore[attr-defined]

    # The book's job is waiting. The button finds it and moves it up, so it stays in the
    # book's trace. The button's own request is a trace of one span.
    job = web.post("/recommend", headers=KEY).json()
    web.headers["X-Service-Key"] = "between-services"
    handler = recommend_handler(queue, WebAppClient(web), object(), None)  # type: ignore[arg-type]
    assert work_once(queue, RECOMMEND, handler, print)
    assert work_once(queue, NOTIFY, lambda job: None, print)

    done = spans.get_finished_spans()
    assert [s.name for s in done] == [
        "POST /finished",
        "POST /recommend",
        "GET /internal/recommend/inputs",
        "PUT /internal/picks/{job_id}",
        "recommend job",
        "notify job",
    ]
    book, button, *rest = done
    assert ids((book, *rest)) == {int(job["trace_id"], 16)}  # what to search for in Jaeger
    assert ids((button,)) != ids((book,))


def test_a_retry_is_a_second_span_in_the_same_trace(spans: InMemorySpanExporter) -> None:
    queue = InMemoryJobQueue()
    with tracing.tracer.start_as_current_span("request"):
        queue.enqueue(NOTIFY)

    def flaky(job: Any) -> None:
        if job.attempts == 1:
            raise RuntimeError("ntfy is down")

    assert work_once(queue, NOTIFY, flaky, print)
    for job in queue._jobs.values():  # don't wait for the backoff
        job.run_at = job.created_at
    assert work_once(queue, NOTIFY, flaky, print)

    done = spans.get_finished_spans()
    assert len(ids(done)) == 1
    tries = [s for s in done if s.name == "notify job"]
    assert [(s.attributes or {})["job.attempt"] for s in tries] == [1, 2]
    assert [s.status.status_code for s in tries] == [StatusCode.ERROR, StatusCode.UNSET]


def test_page_views_are_not_traced(web: TestClient, spans: InMemorySpanExporter) -> None:
    web.get("/health")
    web.get("/api/shelf")
    assert spans.get_finished_spans() == ()


def test_a_tool_call_says_what_it_asked_and_found(spans: InMemorySpanExporter) -> None:
    tools, _ = build_tools([], [{"title": "Babel"}], None)
    friends = next(t for t in tools if t.name == "friends_suggestions")
    with tracing.tracer.start_as_current_span("tool call"):  # made by the Anthropic SDK
        friends.call({})
    [span] = spans.get_finished_spans()
    assert (span.attributes or {})["tool.found"] == "1 books"


def test_without_an_endpoint_nothing_is_traced(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "otlp_endpoint", None)
    before = trace.get_tracer_provider()
    tracing.setup("web")
    assert trace.get_tracer_provider() is before
    with tracing.tracer.start_as_current_span("request"):
        assert tracing.current() is None  # so jobs are stored without a trace


@pytest.mark.skipif(not URL, reason="needs BOOKFINDER_TEST_DATABASE_URL")
def test_postgres_keeps_the_trace_on_the_job(spans: InMemorySpanExporter) -> None:
    assert URL
    PostgresReadingLog(URL).init_schema()
    with psycopg.connect(URL) as conn:
        conn.execute("DELETE FROM jobs")
    queue = PostgresJobQueue(URL)
    with tracing.tracer.start_as_current_span("request"):
        queue.enqueue(NOTIFY)
        expected = tracing.current()
    job = queue.claim(NOTIFY)
    assert job and expected and job.trace == expected
