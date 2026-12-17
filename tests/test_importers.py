from datetime import date
from pathlib import Path

import pytest

from bookfinder.importers import UnknownFormatError, parse_csv

FIXTURES = Path(__file__).parent / "fixtures"


def test_goodreads_keeps_read_books_only() -> None:
    source, books, skipped = parse_csv((FIXTURES / "goodreads.csv").read_text())
    assert source == "goodreads"
    assert [b.title for b in books] == ["Stoner", "Piranesi"]
    assert skipped == 1  # Middlemarch is on to-read
    stoner, piranesi = books
    assert stoner.finished_on == date(2024, 3, 10)
    assert stoner.rating == 5
    assert stoner.isbn == "9781590171998"  # ="..." wrapper removed
    assert stoner.notes == "Quietly devastating."
    # No Date Read: falls back to Date Added; rating 0 means unrated.
    assert piranesi.finished_on == date(2023, 11, 5)
    assert piranesi.rating is None
    assert piranesi.isbn is None


def test_storygraph_rounds_stars_and_drops_uids() -> None:
    source, books, skipped = parse_csv((FIXTURES / "storygraph.csv").read_text())
    assert source == "storygraph"
    assert skipped == 1  # Dune is to-read
    klara, overstory = books
    assert klara.rating == 5  # 4.5 rounds half up
    assert klara.finished_on == date(2024, 2, 20)
    assert overstory.rating == 3
    assert overstory.isbn is None  # StoryGraph UID, not an ISBN


def test_unknown_csv_is_rejected() -> None:
    with pytest.raises(UnknownFormatError):
        parse_csv("name,price\nfoo,1\n")
