from collections.abc import Iterator

import pytest
from fastapi.testclient import TestClient

from bookfinder.config import settings
from bookfinder.main import app

STONER = {"title": "Stoner", "author": "John Williams", "finished_on": "2024-03-10", "rating": 5}


@pytest.fixture
def client(monkeypatch: pytest.MonkeyPatch) -> Iterator[TestClient]:
    monkeypatch.setattr(settings, "database_url", None)  # in-memory store
    monkeypatch.setattr(settings, "api_key", None)
    with TestClient(app) as c:
        yield c


def test_form_page(client: TestClient) -> None:
    res = client.get("/")
    assert res.status_code == 200
    assert "I finished a book" in res.text


def test_add_and_list(client: TestClient) -> None:
    res = client.post("/finished", json=STONER)
    assert res.status_code == 201
    assert res.json()["created"] is True
    books = client.get("/finished").json()
    assert [b["title"] for b in books] == ["Stoner"]


def test_duplicate_is_not_stored_twice(client: TestClient) -> None:
    client.post("/finished", json=STONER)
    res = client.post("/finished", json={**STONER, "title": "stoner "})
    assert res.status_code == 200
    assert res.json()["created"] is False
    assert len(client.get("/finished").json()) == 1


def test_validation(client: TestClient) -> None:
    assert client.post("/finished", json={**STONER, "rating": 6}).status_code == 422
    assert client.post("/finished", json={"title": "", "author": "x"}).status_code == 422


def test_api_key_required_when_set(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "api_key", "secret")
    assert client.post("/finished", json=STONER).status_code == 401
    assert client.post("/finished", json=STONER, headers={"X-API-Key": "nope"}).status_code == 401
    ok = client.post("/finished", json=STONER, headers={"X-API-Key": "secret"})
    assert ok.status_code == 201


def test_sync_needs_token(client: TestClient) -> None:
    assert client.post("/sync/hardcover").status_code == 503
