"""Spine colours for the public shelf, taken from each book's real cover.

The browser can't read pixels from another site's image (CORS), so the server does it
once per book after a sync and stores the result. Cost: one small image download per
book, ever; Pillow work is on a 64x64 thumbnail, so it is effectively O(1) per cover.
"""

from __future__ import annotations

import logging
from io import BytesIO

import httpx
from PIL import Image

from bookfinder.storage.reading_log import FinishedBook, ReadingLog

logger = logging.getLogger("bookfinder.integrations.covers")


def dominant_color(data: bytes) -> str:
    """Most common colour of the cover as #rrggbb, skipping near-white page borders."""
    with Image.open(BytesIO(data)) as img:
        small = img.convert("RGB")
        small.thumbnail((64, 64))
    quantized = small.quantize(colors=6, method=Image.Quantize.MEDIANCUT)
    palette = quantized.getpalette() or []
    # getcolors() on a paletted image gives (pixels, palette index) pairs.
    counts = sorted(quantized.getcolors() or [], key=lambda c: c[0], reverse=True)
    indexes = [c[1] for c in counts if isinstance(c[1], int)]
    if not indexes:
        raise ValueError("empty image")
    rgbs = [tuple(palette[i * 3 : i * 3 + 3]) for i in indexes]
    r, g, b = next((c for c in rgbs if min(c) < 235), rgbs[0])
    return f"#{r:02x}{g:02x}{b:02x}"


def cover_sources(book: FinishedBook) -> list[str]:
    urls = [book.cover_url] if book.cover_url else []
    if book.isbn:
        urls.append(f"https://covers.openlibrary.org/b/isbn/{book.isbn}-S.jpg?default=false")
    return urls


def fill_spine_colors(
    log: ReadingLog, *, limit: int = 40, transport: httpx.BaseTransport | None = None
) -> int:
    """Work out colours for books that don't have one yet. Returns how many were set."""
    done = 0
    with httpx.Client(timeout=10, follow_redirects=True, transport=transport) as client:
        for book in log.missing_spine_colors(limit):
            color = ""
            for url in cover_sources(book):
                try:
                    res = client.get(url)
                    res.raise_for_status()
                    color = dominant_color(res.content)
                    break
                except Exception as exc:  # bad URL, 404, not an image: try the next source
                    logger.info("no cover colour for %r from %s: %s", book.title, url, exc)
            log.set_spine_color(book.id, color)
            done += bool(color)
    return done
