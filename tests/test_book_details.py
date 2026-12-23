from io import BytesIO

import httpx
from PIL import Image

from bookfinder.integrations.book_details import best_match, enrich_suggestions
from bookfinder.integrations.hardcover import CatalogBook, _catalog_book
from bookfinder.storage.suggestions import InMemorySuggestionStore, SuggestionIn


class FakeCatalog:
    def __init__(self, hits: list[CatalogBook], fail: bool = False) -> None:
        self.hits, self.fail, self.queries = hits, fail, []

    def search_books(self, query: str, limit: int = 10) -> list[CatalogBook]:
        self.queries.append(query)
        if self.fail:
            raise RuntimeError("down")
        return self.hits


BABEL = CatalogBook(
    title="Babel: Or the Necessity of Violence",
    author="R. F. Kuang",
    genres=["Fantasy"],
    description="Oxford, 1828. A translator's revolution.",
    isbn="9780063021426",
    cover_url="https://img.test/babel.jpg",
)


def red_cover() -> bytes:
    buf = BytesIO()
    Image.new("RGB", (40, 60), (180, 30, 30)).save(buf, "PNG")
    return buf.getvalue()


def test_details_fill_in_once_and_skip_wrong_books() -> None:
    store = InMemorySuggestionStore()
    babel = store.add(SuggestionIn(title="Babel", author="Kuang", suggested_by="Sam"))
    other = store.add(SuggestionIn(title="Babel", author="Someone Else"))
    transport = httpx.MockTransport(lambda r: httpx.Response(200, content=red_cover()))

    assert enrich_suggestions(store, FakeCatalog([BABEL]), transport=transport) == 1
    rows = {r.id: r for r in store.by_status("pending")}
    assert rows[babel.id].description and rows[babel.id].genres == ["Fantasy"]
    assert rows[babel.id].spine_color == "#b41e1e" and rows[babel.id].isbn == "9780063021426"
    assert rows[other.id].details_checked and rows[other.id].description is None  # wrong author
    assert store.missing_details() == []  # nothing is searched twice


def test_failed_search_is_retried_later() -> None:
    store = InMemorySuggestionStore()
    store.add(SuggestionIn(title="Babel"))
    assert enrich_suggestions(store, FakeCatalog([], fail=True)) == 0
    assert len(store.missing_details()) == 1


def test_best_match_ignores_subtitles_and_case() -> None:
    s = InMemorySuggestionStore().add(SuggestionIn(title="the babel", author=None))
    assert best_match(s, [BABEL]) is BABEL


def test_catalog_hit_reads_isbn_and_image() -> None:
    hit = _catalog_book(
        {"title": "Babel", "author_names": ["R. F. Kuang"], "isbns": ["9780063021426"],
         "image": {"url": "https://img.test/b.jpg"}, "description": "x" * 3000}
    )  # fmt: skip
    assert hit is not None and hit.isbn == "9780063021426"
    assert hit.cover_url == "https://img.test/b.jpg" and len(hit.description or "") == 2000
