"""My 👍/👎 on Claude's picks: stored per run, counted per model, shown as a liked rate."""

from collections.abc import Iterator
from typing import Any

import pytest
from fastapi.testclient import TestClient

from bookfinder.agent.recommender import Pick, RunResult
from bookfinder.config import settings
from bookfinder.main import app
from bookfinder.storage.feedback import FeedbackSummary, InMemoryFeedbackStore

KEY = {"X-API-Key": "secret"}
PICKS = [
    Pick(title="Klara and the Sun", author="Kazuo Ishiguro", reason="Quiet, like Ishiguro."),
    Pick(title="Circe", author="Madeline Miller", reason="Myth, retold."),
]


def run(model: str) -> RunResult:
    return RunResult(
        picks=PICKS, model=model, seconds=1.0, tool_calls=0, input_tokens=0,
        output_tokens=0, steps=[], dropped_already_read=[],
    )  # fmt: skip


@pytest.fixture
def client(monkeypatch: pytest.MonkeyPatch) -> Iterator[TestClient]:
    monkeypatch.setattr(settings, "database_url", None)
    monkeypatch.setattr(settings, "api_key", "secret")
    monkeypatch.setattr(settings, "public_shelf", True)
    monkeypatch.setattr(settings, "ntfy_topic", None)
    with TestClient(app) as c:
        yield c


def vote(client: TestClient, title: str, v: Any) -> Any:
    return client.put("/picks/feedback", json={"title": title, "vote": v}, headers=KEY)


def test_votes_are_private_and_tied_to_current_picks(client: TestClient) -> None:
    assert client.get("/picks").status_code == 401
    assert vote(client, "Circe", "up").status_code == 404  # no picks yet
    client.app.state.services.picks.replace(PICKS, run("claude-sonnet-5-6"))  # type: ignore[attr-defined]
    assert vote(client, "Not a pick", "up").status_code == 404
    assert client.put("/picks/feedback", json={"title": "Circe", "vote": "up"}).status_code == 401


def test_vote_change_and_take_back(client: TestClient) -> None:
    client.app.state.services.picks.replace(PICKS, run("claude-sonnet-5-6"))  # type: ignore[attr-defined]
    assert vote(client, "Circe", "up").json() == {"up": 1, "down": 0, "liked_rate": 1.0}
    vote(client, "Klara and the Sun", "down")
    vote(client, "Circe", "down")  # changed my mind: still one vote per pick
    mine = client.get("/picks", headers=KEY).json()
    assert [p["vote"] for p in mine["picks"]] == ["down", "down"]
    assert mine["feedback"]["liked_rate"] == 0.0
    vote(client, "Circe", None)  # take it back
    assert client.get("/picks", headers=KEY).json()["feedback"] == {
        "up": 0, "down": 1, "liked_rate": 0.0,
    }  # fmt: skip


def test_votes_survive_a_new_run_and_show_on_the_shelf(client: TestClient) -> None:
    picks = client.app.state.services.picks  # type: ignore[attr-defined]
    picks.replace(PICKS, run("claude-opus-5-6"))
    vote(client, "Circe", "up")
    picks.replace(PICKS, run("claude-sonnet-5-6"))  # new run: fresh, unvoted picks
    mine = client.get("/picks", headers=KEY).json()
    assert [p["vote"] for p in mine["picks"]] == [None, None]
    vote(client, "Circe", "down")
    mine = client.get("/picks", headers=KEY).json()
    assert mine["by_model"] == {
        "claude-opus-5-6": {"up": 1, "down": 0, "liked_rate": 1.0},
        "claude-sonnet-5-6": {"up": 0, "down": 1, "liked_rate": 0.0},
    }
    shelf = client.get("/api/shelf").json()
    assert shelf["pick_feedback"] == {"up": 1, "down": 1, "liked_rate": 0.5}  # counts only


def test_no_votes_means_no_rate() -> None:
    assert FeedbackSummary().liked_rate is None
    assert InMemoryFeedbackStore().summary() == FeedbackSummary()
