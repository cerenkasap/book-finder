"""Import reading history from Goodreads or StoryGraph CSV exports.

Neither site has a usable public API (Goodreads closed its API in 2020), but both
let you export your library as CSV. We detect the format from the header row,
keep only books marked as read, and map them to FinishedBookIn.

Cost: one pass over the rows, O(n).
"""

from __future__ import annotations

import csv
import io
from collections.abc import Iterator, Sequence
from datetime import date, datetime
from decimal import ROUND_HALF_UP, Decimal

from bookfinder.reading_log import FinishedBookIn, Source

GOODREADS_COLUMNS = {"Title", "Author", "Exclusive Shelf", "Date Read", "My Rating"}
STORYGRAPH_COLUMNS = {"Title", "Authors", "Read Status", "Last Date Read", "Star Rating"}


class UnknownFormatError(ValueError):
    pass


def detect_format(header: Sequence[str]) -> Source:
    cols = {h.strip() for h in header}
    if cols >= GOODREADS_COLUMNS:
        return "goodreads"
    if cols >= STORYGRAPH_COLUMNS:
        return "storygraph"
    raise UnknownFormatError(
        "Expected a Goodreads or StoryGraph CSV export (header not recognized)"
    )


def _parse_date(value: str) -> date | None:
    value = value.strip()
    for fmt in ("%Y/%m/%d", "%Y-%m-%d"):
        try:
            return datetime.strptime(value, fmt).date()
        except ValueError:
            continue
    return None


def _parse_rating(value: str) -> int | None:
    """Goodreads uses 0 for 'not rated'; StoryGraph allows quarter stars (4.25)."""
    try:
        stars = Decimal(value.strip())
    except ArithmeticError:
        return None
    rounded = int(stars.quantize(Decimal(1), rounding=ROUND_HALF_UP))
    return rounded if 1 <= rounded <= 5 else None


def _clean_isbn(value: str) -> str | None:
    # Goodreads wraps ISBNs as ="9780..." so spreadsheets keep leading zeros.
    digits = value.strip().removeprefix("=").strip('"').strip()
    return digits or None


def parse_csv(text: str) -> tuple[Source, list[FinishedBookIn], int]:
    """Returns (format, books, skipped). Skipped = rows not marked read or missing data."""
    reader = csv.DictReader(io.StringIO(text.lstrip("\ufeff")))
    source = detect_format(reader.fieldnames or [])
    rows = _goodreads(reader) if source == "goodreads" else _storygraph(reader)
    books: list[FinishedBookIn] = []
    skipped = 0
    for book in rows:
        if book is None:
            skipped += 1
        else:
            books.append(book)
    return source, books, skipped


def _goodreads(reader: csv.DictReader[str]) -> Iterator[FinishedBookIn | None]:
    for row in reader:
        if row.get("Exclusive Shelf", "").strip() != "read":
            yield None
            continue
        finished = _parse_date(row.get("Date Read", "")) or _parse_date(row.get("Date Added", ""))
        yield _build(
            title=row.get("Title", ""),
            author=row.get("Author", ""),
            finished_on=finished,
            rating=_parse_rating(row.get("My Rating", "")),
            isbn=_clean_isbn(row.get("ISBN13", "")) or _clean_isbn(row.get("ISBN", "")),
            notes=row.get("My Review") or None,
            source="goodreads",
        )


def _storygraph(reader: csv.DictReader[str]) -> Iterator[FinishedBookIn | None]:
    for row in reader:
        if row.get("Read Status", "").strip() != "read":
            yield None
            continue
        finished = _parse_date(row.get("Last Date Read", "")) or _parse_date(
            row.get("Date Added", "")
        )
        yield _build(
            title=row.get("Title", ""),
            author=row.get("Authors", ""),
            finished_on=finished,
            rating=_parse_rating(row.get("Star Rating", "")),
            isbn=_clean_isbn(row.get("ISBN/UID", "")),
            notes=row.get("Review") or None,
            source="storygraph",
        )


def _build(
    *,
    title: str,
    author: str,
    finished_on: date | None,
    rating: int | None,
    isbn: str | None,
    notes: str | None,
    source: Source,
) -> FinishedBookIn | None:
    title, author = title.strip(), author.strip()
    if not title or not author or finished_on is None:
        return None
    if isbn is not None and len(isbn) > 20:  # StoryGraph UIDs for books without an ISBN
        isbn = None
    return FinishedBookIn(
        title=title[:300],
        author=author[:200],
        finished_on=finished_on,
        rating=rating,
        notes=notes[:2000] if notes else None,
        isbn=isbn,
        source=source,
    )
