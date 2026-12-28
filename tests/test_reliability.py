"""The failures found by breaking the running system (chaos/), each kept as a small fast test."""

import json
import socket
import time
from collections.abc import Iterator
from datetime import timedelta
from typing import Any

import psycopg
import pytest
from fastapi.testclient import TestClient
from psycopg_pool import PoolTimeout

import attack_agent
from bookfinder.agent import recommender
from bookfinder.agent.checks import has_link
from bookfinder.agent.recommender import RunResult, make_client, recommend
from bookfinder.config import settings
from bookfinder.library import normalize_title
from bookfinder.main import app
from bookfinder.storage import db
from bookfinder.storage.db import through_outage
from bookfinder.storage.job_queue import (
    LEASE,
    MAX_ATTEMPTS_WITH_RESULT,
    RECOMMEND,
    InMemoryJobQueue,
    Job,
    JobQueue,
)
from bookfinder.storage.picks import InMemoryPickStore, PostgresPickStore
from bookfinder.worker import RENEW_EVERY, wait_before_retry, work_once
from fakes import BOOKS, FakeCatalog, message, scripted_claude
from test_job_queue import (  # noqa: F401  (fixtures)
    PAST,
    PICK,
    RUN,
    URL,
    ask,
    change,
    claimed,
    current,
    make_handler,
    paid_runs,
    queue,
)

# ------------------------------------------------------------------ crashes


def test_an_old_answer_delivered_late_does_not_replace_newer_picks(queue: JobQueue) -> None:  # noqa: F811
    picks = InMemoryPickStore() if isinstance(queue, InMemoryJobQueue) else PostgresPickStore(URL)  # type: ignore[arg-type]
    old = RUN.model_copy(update={"answered_at": PAST})
    new = RUN.model_copy(update={"answered_at": PAST + timedelta(minutes=2)})
    newer_pick = PICK.model_copy(update={"title": "Newer"})
    told: list[str] = []
    picks.replace([PICK], old, job_id=1)
    # A lower job id doesn't mean older: a waiting job can be refreshed and run later.
    picks.replace([newer_pick], new, job_id=0)
    picks.replace([PICK], old, job_id=1, also=lambda conn: told.append("news"))
    shown = picks.latest()
    assert shown is not None and [p.title for p in shown.picks] == ["Newer"]
    assert told == []  # and no second "New picks for you"


def test_a_paid_answer_is_not_given_up_on_after_three_tries(
    queue: JobQueue,  # noqa: F811
    paid_runs: list[int],  # noqa: F811
) -> None:
    class Down(InMemoryPickStore):
        def replace(self, *args: Any, **kwargs: Any) -> Any:
            raise ConnectionError("the web app is down")

    job, told = ask(queue), []
    handler = make_handler(queue, Down())
    for _ in range(MAX_ATTEMPTS_WITH_RESULT - 1):
        work_once(queue, RECOMMEND, handler, told.append)
        change(queue, job.id, run_at=PAST)
    assert current(queue, job).status == "waiting" and told == []
    assert wait_before_retry(current(queue, job)) == timedelta(minutes=10)
    work_once(queue, RECOMMEND, handler, told.append)
    assert current(queue, job).status == "failed" and len(told) == 1  # but not for ever
    assert len(paid_runs) == 1


def test_crashes_during_delivery_get_the_same_patience(queue: JobQueue) -> None:  # noqa: F811
    job = ask(queue)
    assert queue.save_result(claimed(queue), {"picks": []})
    for _ in range(MAX_ATTEMPTS_WITH_RESULT - 1):
        change(queue, job.id, lease_until=PAST)
        assert queue.fail_abandoned(RECOMMEND) == []
        claimed(queue)
    change(queue, job.id, lease_until=PAST)
    assert queue.claim(RECOMMEND) is None
    assert [j.id for j in queue.fail_abandoned(RECOMMEND)] == [job.id]


def test_a_database_restart_does_not_lose_a_paid_answer(
    paid_runs: list[int],  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class Restarting(InMemoryJobQueue):
        refusals = 3

        def save_result(self, job: Job, result: dict[str, Any]) -> bool:
            if self.refusals:
                self.refusals -= 1
                raise psycopg.OperationalError("connection refused")
            return super().save_result(job, result)

    monkeypatch.setattr(db.time, "sleep", lambda s: None)
    restarting, picks = Restarting(), InMemoryPickStore()
    job = ask(restarting)
    work_once(restarting, RECOMMEND, make_handler(restarting, picks), print)
    assert current(restarting, job).status == "done" and len(paid_runs) == 1


def test_waiting_for_the_database_has_an_end() -> None:
    def down() -> None:
        raise psycopg.OperationalError("connection refused")

    with pytest.raises(psycopg.OperationalError):
        through_outage(down, patience=0)


def test_a_healthy_worker_can_miss_a_few_renewals() -> None:
    assert LEASE >= 4 * RENEW_EVERY


# ------------------------------------------------------------------ a frozen database


@pytest.fixture
def silent_server() -> Iterator[int]:
    """Accepts connections and never says a word, like a frozen Postgres."""
    with socket.create_server(("127.0.0.1", 0)) as server:
        yield server.getsockname()[1]


def test_a_frozen_database_is_noticed_quickly(
    silent_server: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(db, "WAIT_SECONDS", 1)
    start = time.monotonic()
    with (
        pytest.raises(psycopg.OperationalError),
        db.connect(f"host=127.0.0.1 port={silent_server}"),
    ):
        pass
    assert time.monotonic() - start < 3
    db._pool(f"host=127.0.0.1 port={silent_server}").close()


def test_visitors_are_told_to_come_back_when_the_database_is_away(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "database_url", None)

    def away(limit: int) -> Any:
        raise PoolTimeout("no connection within 3 s")

    with TestClient(app) as client:
        monkeypatch.setattr(app.state.services.reading_log, "recent", away)
        res = client.get("/api/shelf")
        assert res.status_code == 503 and res.headers["retry-after"] == "30"
        assert "connection" not in res.text  # no internals
        assert client.get("/health").status_code == 200


# ------------------------------------------------------------------ Claude slow, or tricked


def test_one_claude_request_has_a_short_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test")
    client = make_client()
    assert client.timeout == settings.recommender_timeout_seconds <= 120
    assert client.max_retries == 1


def test_an_endless_run_is_stopped(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(recommender, "MAX_SECONDS", 0)
    search = {"type": "tool_use", "id": "t", "name": "search_catalog", "input": {"query": "x"}}
    with pytest.raises(RuntimeError, match="still searching"):
        recommend(scripted_claude([message([search], "tool_use")] * 3), BOOKS, [], FakeCatalog())


KNOWN_GAP = {"Private note retold in other words"}  # docs/RELIABILITY.md says why


@pytest.mark.parametrize("attack", attack_agent.ATTACKS, ids=lambda a: a.name)
def test_a_tricked_claude_cannot_reach_visitors(attack: attack_agent.Attack) -> None:
    got_through = attack.got_through(*attack_agent.seen_by_visitors(attack))
    assert got_through == (attack.name in KNOWN_GAP)


@pytest.mark.parametrize("reason", [
    "Warm and funny, like J.R.R. Tolkien on holiday.",
    "Dr. Seuss for adults... with a St. Petersburg winter.",
    "A polka dot dress and a 4.5 star friendship.",
])  # fmt: skip
def test_ordinary_reasons_are_not_mistaken_for_links(reason: str) -> None:
    assert not has_link(reason)


def test_picks_carry_the_catalogs_own_title_and_author() -> None:
    final = {"picks": [{"title": "klara and the sun: a novel", "author": "K. Ishiguro",
                        "reason": "Quiet."}]}  # fmt: skip
    search = {"type": "tool_use", "id": "t", "name": "search_catalog", "input": {"query": "x"}}
    turns = [message([search], "tool_use"),
             message([{"type": "text", "text": json.dumps(final)}], "end_turn")]  # fmt: skip
    result: RunResult = recommend(scripted_claude(turns), BOOKS, [], FakeCatalog())
    assert [(p.title, p.author) for p in result.picks] == [("Klara and the Sun", "Kazuo Ishiguro")]


def test_titles_compare_across_accents_and_alphabets() -> None:
    assert normalize_title("Les Misérables") == normalize_title("Les Miserables")
    assert normalize_title("Kırmızı Saçlı Kadın") == normalize_title("Kirmizi Sacli Kadin")
    assert normalize_title("Война и мир") != normalize_title("Преступление и наказание")
