from collections.abc import Iterator

import pytest
from fastapi.testclient import TestClient

from bookfinder.config import settings
from bookfinder.integrations.notify import Push
from bookfinder.main import app
from bookfinder.routes import suggestions
from bookfinder.storage.suggestions import RateLimiter

STONER = {
    "title": "Stoner",
    "author": "John Williams",
    "finished_on": "2024-03-10",
    "rating": 5,
    "notes": "private thoughts",
    "isbn": "9781590171998",
}


@pytest.fixture
def client(monkeypatch: pytest.MonkeyPatch) -> Iterator[TestClient]:
    monkeypatch.setattr(settings, "database_url", None)
    monkeypatch.setattr(settings, "api_key", "secret")
    monkeypatch.setattr(settings, "owner_name", "Ceren")
    monkeypatch.setattr(settings, "public_shelf", True)
    monkeypatch.setattr(settings, "public_ratings", False)
    monkeypatch.setattr(settings, "ntfy_topic", None)
    with TestClient(app) as c:
        c.post("/finished", json=STONER, headers={"X-API-Key": "secret"})
        yield c


def test_shelf_is_public_and_hides_private_fields(client: TestClient) -> None:
    data = client.get("/api/shelf").json()
    assert data["owner"] == "Ceren"
    [book] = data["books"]
    assert book["title"] == "Stoner" and book["author"] == "John Williams"
    assert book["rating"] is None  # ratings off
    assert "notes" not in book and "id" not in book
    assert book["cover_url"].startswith("https://covers.openlibrary.org/b/isbn/9781590171998")


def test_shelf_page_fills_share_preview(client: TestClient) -> None:
    html = client.get("/shelf").text
    assert '<meta property="og:title" content="Ceren&#x27;s library">' in html
    assert "1 books read" in html or "1 book" in html
    assert "{{" not in html


def test_pages_load_their_css_and_js(client: TestClient) -> None:
    for page, name in (("/shelf", "shelf"), ("/me", "me")):
        html = client.get(page).text
        for asset in (f"/static/{name}.css", f"/static/{name}.js"):
            assert asset in html
            assert client.get(asset).status_code == 200, asset


def test_shelf_can_be_turned_off(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "public_shelf", False)
    assert client.get("/shelf").status_code == 404
    assert client.get("/api/shelf").status_code == 404


def test_suggestion_flow(client: TestClient) -> None:
    key = {"X-API-Key": "secret"}
    res = client.post("/api/suggestions", json={"title": "Piranesi", "suggested_by": "Ada"})
    assert res.status_code == 201
    assert client.get("/api/shelf").json()["suggestions"] == []  # hidden until approved
    assert client.get("/suggestions").status_code == 401
    [pending] = client.get("/suggestions", headers=key).json()
    assert client.post(f"/suggestions/{pending['id']}/approve", headers=key).status_code == 200
    assert client.get("/api/shelf").json()["suggestions"] == [
        {"title": "Piranesi", "author": None, "suggested_by": "Ada", "description": None,
         "genres": [], "cover_url": None, "spine_color": None}
    ]  # fmt: skip
    assert client.post("/suggestions/999/approve", headers=key).status_code == 404
    assert client.post(f"/suggestions/{pending['id']}/delete", headers=key).status_code == 404


def test_same_book_from_two_friends_is_one_spine(client: TestClient) -> None:
    key = {"X-API-Key": "secret"}
    for body in [
        {"title": "Piranesi", "author": "Susanna Clarke", "suggested_by": "Ada"},
        {"title": "piranesi: a novel", "suggested_by": "Ben"},
        {"title": "Piranesi", "suggested_by": "Ada"},  # same friend twice counts once
        {"title": "Circe", "suggested_by": "Cem"},
    ]:
        client.post("/api/suggestions", json=body)
    for s in client.get("/suggestions", headers=key).json():
        client.post(f"/suggestions/{s['id']}/approve", headers=key)
    shelf = client.get("/api/shelf").json()["suggestions"]
    by_title = {s["title"].lower(): s for s in shelf}
    assert len(shelf) == 2
    assert by_title["circe"]["suggested_by"] == "Cem"
    assert by_title["piranesi"]["suggested_by"] == "Ada and Ben"
    assert by_title["piranesi"]["author"] == "Susanna Clarke"


def test_honeypot_is_silently_dropped(client: TestClient) -> None:
    res = client.post("/api/suggestions", json={"title": "Spam", "website": "http://x"})
    assert res.status_code == 201
    assert client.get("/suggestions", headers={"X-API-Key": "secret"}).json() == []


def test_suggestions_are_rate_limited(client: TestClient) -> None:
    codes = [
        client.post(
            "/api/suggestions",
            json={"title": f"Book {i}"},
            headers={"X-Forwarded-For": "203.0.113.9"},
        ).status_code
        for i in range(6)
    ]
    assert codes == [201] * 5 + [429]


def test_rate_limiter_window() -> None:
    rl = RateLimiter(limit=2, window=10)
    assert rl.allow("a", now=0) and rl.allow("a", now=1)
    assert not rl.allow("a", now=2)
    assert rl.allow("b", now=2)  # per key
    assert rl.allow("a", now=11.5)  # first hit expired


def test_library_title_reads_naturally(client: TestClient) -> None:
    from bookfinder.shelf import library_title

    assert library_title("Ceren") == "Ceren's library"
    assert library_title("My") == "My library"
    data = client.get("/api/shelf").json()
    assert data["title"] == library_title(data["owner"])
    assert "quotes" not in data  # quotes were removed from the public page


def _png(rgb: tuple[int, int, int], border: bool = True) -> bytes:
    from io import BytesIO

    from PIL import Image

    img = Image.new("RGB", (40, 60), (255, 255, 255) if border else rgb)
    img.paste(Image.new("RGB", (30, 50), rgb), (5, 5))
    out = BytesIO()
    img.save(out, "PNG")
    return out.getvalue()


def test_dominant_color_skips_white_border() -> None:
    from bookfinder.integrations.covers import dominant_color

    assert dominant_color(_png((30, 60, 120))) == "#1e3c78"


def test_spine_colors_fill_from_covers(client: TestClient) -> None:
    import httpx

    from bookfinder.integrations.covers import fill_spine_colors

    key = {"X-API-Key": "secret"}
    client.post(
        "/finished",
        json={"title": "Dune", "author": "Frank Herbert", "cover_url": "https://img.test/dune.png"},
        headers=key,
    )
    client.post(
        "/finished",
        json={"title": "Lost", "author": "Nobody", "cover_url": "https://img.test/missing.png"},
        headers=key,
    )

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/dune.png":
            return httpx.Response(200, content=_png((200, 120, 40)))
        return httpx.Response(404)

    log = client.app.state.services.reading_log  # type: ignore[attr-defined]
    assert fill_spine_colors(log, transport=httpx.MockTransport(handler)) == 1
    assert log.missing_spine_colors(10) == []  # the failed one is marked, not retried
    books = {b["title"]: b for b in client.get("/api/shelf").json()["books"]}
    assert books["Dune"]["spine_color"] == "#c87828"
    assert books["Lost"]["spine_color"] is None


def test_suggestion_push_opens_the_private_page(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    queued: list[Push] = []
    monkeypatch.setattr(suggestions, "queue_push", lambda queue, push, conn: queued.append(push))
    client.post(
        "/api/suggestions",
        json={"title": "Piranesi", "suggested_by": "Ada"},
        headers={"host": "books.example.com", "x-forwarded-for": "203.0.113.9"},
    )
    assert [p.click for p in queued] == ["https://books.example.com/me"]  # / now goes to the shelf
