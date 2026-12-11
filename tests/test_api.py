from fastapi.testclient import TestClient

from bookfinder.main import app


def test_health() -> None:
    with TestClient(app) as client:
        assert client.get("/health").json() == {"status": "ok"}


def test_search_ok() -> None:
    with TestClient(app) as client:
        res = client.get("/search", params={"q": "advice on writing", "k": 3})
        assert res.status_code == 200
        assert res.json()["results"][0]["book"]["id"] == "b3"


def test_search_validates_input() -> None:
    with TestClient(app) as client:
        assert client.get("/search", params={"q": ""}).status_code == 422
        assert client.get("/search", params={"q": "x", "k": 99}).status_code == 422
