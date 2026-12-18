from collections.abc import Iterator

import pytest
from fastapi.testclient import TestClient

from bookfinder.config import settings
from bookfinder.main import app
from bookfinder.suggestions import RateLimiter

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
        {"title": "Piranesi", "author": None, "suggested_by": "Ada"}
    ]
    assert client.post("/suggestions/999/approve", headers=key).status_code == 404
    assert client.post(f"/suggestions/{pending['id']}/delete", headers=key).status_code == 404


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


def test_blog_quotes_parse_and_attach(client: TestClient) -> None:
    from pathlib import Path

    from bookfinder.blog import parse_post

    html = (Path(__file__).parent / "fixtures" / "reading_challenge.html").read_text()
    quotes = parse_post(html, 2026, "https://example.com/post")
    assert [(q.book_title, q.author) for q in quotes] == [
        ("The Little Book of Rest", "Stephanie Thomas"),
        ("Something to Hold Onto", "Kate Robson"),
        ("Anxiety", "The School of Life"),
        ("Love Yourself Like Your Life Depends on It", "Kamal Ravikant"),
    ]
    assert quotes[0].text == "Don’t wait for life to be easy, as it will always be complex."
    assert quotes[1].text.count("\n") == 1  # two paragraphs, one quote
    assert quotes[2].text == "Too much of our past is inside us & we don’t recognize it."
    assert quotes[3].text.startswith("“Return")  # keeps marks around inner speech
    # Trailing "Thanks for reading ... by the way." is not mistaken for a book.

    store = client.app.state.quotes  # type: ignore[attr-defined]
    store.replace_year(2026, quotes)
    client.post(
        "/finished",
        json={"title": "Anxiety", "author": "The School of Life"},
        headers={"X-API-Key": "secret"},
    )
    data = client.get("/api/shelf").json()
    assert len(data["quotes"]) == 4
    anxiety = next(b for b in data["books"] if b["title"] == "Anxiety")
    assert anxiety["quote"].startswith("Too much of our past")


def test_blog_sync_needs_url(client: TestClient) -> None:
    assert client.post("/sync/blog", headers={"X-API-Key": "secret"}).status_code == 503


def test_sync_blog_end_to_end() -> None:
    from pathlib import Path

    import httpx

    from bookfinder.blog import InMemoryQuoteStore, sync_blog

    post = (Path(__file__).parent / "fixtures" / "reading_challenge.html").read_text()
    sitemap = (
        "<urlset><url><loc>https://blog.test/post/my-reading-challenge-for-2026-5-25</loc></url>"
        "<url><loc>https://blog.test/post/brunch-spots-2026</loc></url></urlset>"
    )

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/blog-posts-sitemap.xml":
            return httpx.Response(200, text=sitemap)
        assert request.url.path == "/post/my-reading-challenge-for-2026-5-25"
        return httpx.Response(200, text=post)

    store = InMemoryQuoteStore()
    result = sync_blog("https://blog.test", store, transport=httpx.MockTransport(handler))
    assert (result.posts, result.quotes) == (1, 4)
    assert {q.year for q in store.all()} == {2026}
