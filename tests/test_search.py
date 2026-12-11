from pathlib import Path

from bookfinder.search import SearchIndex, load_books, tokenize

DATA = Path(__file__).resolve().parent.parent / "data" / "sample_books.json"


def test_tokenize_drops_stopwords() -> None:
    assert tokenize("The quiet books about attention") == {"quiet", "attention"}


def test_short_quiet_query_finds_keegan() -> None:
    index = SearchIndex(load_books(DATA))
    ids = [b.id for b, _ in index.search("quiet short novella", k=3)]
    assert "b6" in ids and "b7" in ids


def test_no_match_returns_empty() -> None:
    index = SearchIndex(load_books(DATA))
    assert index.search("zzzz", k=5) == []
