"""Look up friends' book suggestions in the Hardcover catalog.

A suggestion is only a title and maybe an author, typed by a visitor. To show it like the
books you read (a blurb on click, a genre, a spine in the cover's colour), we search the
catalog once per suggestion and keep what we find. A suggestion that matches nothing is
marked as checked too, so it isn't searched again.
"""

from __future__ import annotations

import logging
from typing import Protocol

import httpx

from bookfinder.integrations.covers import dominant_color
from bookfinder.integrations.hardcover import CatalogBook
from bookfinder.library import normalize_title
from bookfinder.storage.suggestions import BookDetails, Suggestion, SuggestionStore

logger = logging.getLogger("bookfinder.integrations.book_details")


class Catalog(Protocol):
    def search_books(self, query: str, limit: int = 10) -> list[CatalogBook]: ...


def best_match(s: Suggestion, hits: list[CatalogBook]) -> CatalogBook | None:
    """Same title (ignoring subtitles and "The"), and the same author when one was given.

    Better no blurb than the wrong book's blurb, so anything less is no match.
    """
    want = normalize_title(s.title)
    surname = (s.author or "").split()[-1].lower() if s.author and s.author.split() else ""
    for hit in hits:
        if normalize_title(hit.title) == want and surname in hit.author.lower():
            return hit
    return None


def cover_color(client: httpx.Client, hit: CatalogBook) -> str | None:
    urls = [hit.cover_url] if hit.cover_url else []
    if hit.isbn:
        urls.append(f"https://covers.openlibrary.org/b/isbn/{hit.isbn}-S.jpg?default=false")
    for url in urls:
        try:
            res = client.get(url)
            res.raise_for_status()
            return dominant_color(res.content)
        except Exception as exc:  # bad URL, 404, not an image: try the next source
            logger.info("no cover colour for %r from %s: %s", hit.title, url, exc)
    return None


def enrich_suggestions(
    store: SuggestionStore,
    catalog: Catalog,
    *,
    limit: int = 20,
    transport: httpx.BaseTransport | None = None,
) -> int:
    """Fill in details for suggestions not looked up yet. Returns how many matched."""
    matched = 0
    with httpx.Client(timeout=10, follow_redirects=True, transport=transport) as client:
        for s in store.missing_details(limit):
            try:
                hits = catalog.search_books(f"{s.title} {s.author or ''}".strip(), 5)
            except Exception:
                logger.exception("catalog search failed for suggestion %s", s.id)
                continue  # leave it unchecked so the next run retries
            hit = best_match(s, hits)
            details = BookDetails()
            if hit is not None:
                matched += 1
                details = BookDetails(
                    description=hit.description,
                    genres=hit.genres,
                    isbn=hit.isbn,
                    spine_color=cover_color(client, hit),
                )
            store.set_details(s.id, details)
    return matched
