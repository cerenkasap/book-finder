"""Security headers on every response, and pages that work under the strict policy."""

import re
from collections.abc import Iterator
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from bookfinder.config import settings
from bookfinder.main import app

STATIC = Path(__file__).resolve().parent.parent / "src" / "bookfinder" / "static"


@pytest.fixture
def client(monkeypatch: pytest.MonkeyPatch) -> Iterator[TestClient]:
    monkeypatch.setattr(settings, "database_url", None)
    monkeypatch.setattr(settings, "public_shelf", True)
    with TestClient(app) as c:
        yield c


@pytest.mark.parametrize("path", ["/shelf", "/me", "/api/shelf", "/static/shelf.js", "/nope"])
def test_every_response_has_the_headers(client: TestClient, path: str) -> None:
    h = client.get(path).headers
    csp = h["content-security-policy"]
    assert "script-src 'self'" in csp and "frame-ancestors 'none'" in csp
    assert "unsafe-inline" not in csp and "unsafe-eval" not in csp
    assert h["x-content-type-options"] == "nosniff"
    assert h["x-frame-options"] == "DENY"
    assert h["referrer-policy"] == "strict-origin-when-cross-origin"


def test_api_docs_keep_working(client: TestClient) -> None:
    h = client.get("/docs").headers  # its scripts come from a CDN
    assert "content-security-policy" not in h
    assert h["x-frame-options"] == "DENY"


def test_pages_have_nothing_inline_that_the_policy_blocks() -> None:
    for page in STATIC.glob("*.html"):
        html = page.read_text()
        assert not re.search(r"<script(?![^>]*\bsrc=)", html), f"inline script in {page.name}"
        assert " style=" not in html, f"inline style in {page.name}"
        assert not re.search(r"\son[a-z]+=", html), f"inline handler in {page.name}"
