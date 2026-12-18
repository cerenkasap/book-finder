"""Import book quotes from the owner's reading-challenge blog posts.

The posts (one per year, on a Wix site) follow a simple pattern:

    <p>Title by Author</p>
    <p>"A quote, sometimes spanning
    <p>more than one paragraph."</p>

We find the posts through the blog's sitemap (slug "my-reading-challenge-for-<year>..."),
read the <p> text in order, and pair each "Title by Author" line with the quote after it.
Re-importing a post replaces its quotes, so edits on the blog flow through.
"""

from __future__ import annotations

import logging
import re
from datetime import UTC, datetime
from html.parser import HTMLParser
from typing import Protocol

import httpx
import psycopg
from psycopg.rows import dict_row
from pydantic import BaseModel

logger = logging.getLogger("bookfinder.blog")

POST_SLUG = re.compile(r"/post/my-reading-challenge-for-(\d{4})")
OPEN_QUOTES = ('"', "“", "”", "„", "«", "'", "‘")  # ” too: a typo seen in one post
CLOSE_QUOTES = ('"', "”", "»", "'", "’")


class Quote(BaseModel):
    year: int
    position: int
    book_title: str
    author: str
    text: str
    source_url: str


class _Paragraphs(HTMLParser):
    """Collects the text of every <p>, in document order."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.paragraphs: list[str] = []
        self._depth = 0
        self._buf: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "p":
            self._depth += 1
            if self._depth == 1:
                self._buf = []
        elif tag == "br" and self._depth:
            self._buf.append(" ")

    def handle_endtag(self, tag: str) -> None:
        if tag == "p" and self._depth:
            self._depth -= 1
            if self._depth == 0:
                text = " ".join("".join(self._buf).split())
                if text:
                    self.paragraphs.append(text)

    def handle_data(self, data: str) -> None:
        if self._depth:
            self._buf.append(data)


def paragraphs(html: str) -> list[str]:
    parser = _Paragraphs()
    parser.feed(html)
    return parser.paragraphs


def _is_quote_start(text: str) -> bool:
    return text.startswith(OPEN_QUOTES) or text.startswith("..") or text.startswith("…")


def _book_line(text: str) -> tuple[str, str] | None:
    """'Title by Author' -> (title, author). rsplit: titles can contain 'by' too."""
    if _is_quote_start(text) or len(text) > 250 or " by " not in text:
        return None
    title, author = (part.strip() for part in text.rsplit(" by ", 1))
    return (title, author) if title and author and len(author) <= 80 else None


def _strip_quotes(text: str) -> str:
    text = text.strip()
    if text.startswith(OPEN_QUOTES) and text.endswith(CLOSE_QUOTES) and len(text) > 2:
        inner = text[1:-1]
        # Keep the marks when the quote itself contains quoted speech ("“A,” she said. “B.”").
        if not any(q in inner for q in ('"', "“", "”")):
            return inner.strip()
    return text


def parse_post(html: str, year: int, url: str) -> list[Quote]:
    """One pass over the paragraphs: O(n)."""
    paras = paragraphs(html)
    quotes: list[Quote] = []
    i = 0
    while i < len(paras):
        book = _book_line(paras[i])
        if book is None or i + 1 >= len(paras) or not _is_quote_start(paras[i + 1]):
            i += 1
            continue
        parts = [paras[i + 1]]
        i += 2
        # A quote can run over several paragraphs until its closing mark.
        while (
            i < len(paras) and not parts[-1].endswith(CLOSE_QUOTES) and _book_line(paras[i]) is None
        ):
            parts.append(paras[i])
            i += 1
        quotes.append(
            Quote(
                year=year,
                position=len(quotes),
                book_title=book[0],
                author=book[1],
                text=_strip_quotes("\n".join(parts)),
                source_url=url,
            )
        )
    return quotes


def find_posts(base_url: str, http: httpx.Client) -> dict[int, str]:
    """year -> post URL, from the Wix blog sitemap."""
    xml = http.get(f"{base_url.rstrip('/')}/blog-posts-sitemap.xml").text
    posts: dict[int, str] = {}
    for url in re.findall(r"<loc>([^<]+)</loc>", xml):
        m = POST_SLUG.search(url)
        if m:
            posts[int(m.group(1))] = url.strip()
    return posts


class QuoteStore(Protocol):
    def replace_year(self, year: int, quotes: list[Quote]) -> None: ...
    def all(self) -> list[Quote]: ...


class InMemoryQuoteStore:
    def __init__(self) -> None:
        self._by_year: dict[int, list[Quote]] = {}

    def replace_year(self, year: int, quotes: list[Quote]) -> None:
        self._by_year[year] = quotes

    def all(self) -> list[Quote]:
        return [q for y in sorted(self._by_year, reverse=True) for q in self._by_year[y]]


class PostgresQuoteStore:
    def __init__(self, url: str) -> None:
        self.url = url

    def replace_year(self, year: int, quotes: list[Quote]) -> None:
        # One transaction: visitors never see a half-imported year.
        with psycopg.connect(self.url) as conn:
            conn.execute("DELETE FROM quotes WHERE year = %s", (year,))
            with conn.cursor() as cur:
                cur.executemany(
                    """
                    INSERT INTO quotes (year, position, book_title, author, text, source_url)
                    VALUES (%(year)s, %(position)s, %(book_title)s, %(author)s, %(text)s,
                            %(source_url)s)
                    """,
                    [q.model_dump() for q in quotes],
                )

    def all(self) -> list[Quote]:
        with psycopg.connect(self.url) as conn, conn.cursor(row_factory=dict_row) as cur:
            rows = cur.execute(
                "SELECT year, position, book_title, author, text, source_url FROM quotes "
                "ORDER BY year DESC, position"
            ).fetchall()
        return [Quote(**r) for r in rows]


class BlogSyncResult(BaseModel):
    posts: int
    quotes: int
    synced_at: datetime


def sync_blog(
    base_url: str, store: QuoteStore, transport: httpx.BaseTransport | None = None
) -> BlogSyncResult:
    headers = {"user-agent": "bookfinder (personal quote import)"}
    with httpx.Client(
        timeout=30, follow_redirects=True, headers=headers, transport=transport
    ) as http:
        posts = find_posts(base_url, http)
        total = 0
        for year, url in sorted(posts.items()):
            quotes = parse_post(http.get(url).text, year, url)
            if quotes:  # never wipe a year because a page failed to parse
                store.replace_year(year, quotes)
            total += len(quotes)
            logger.info("blog %s: %d quotes", year, len(quotes))
    return BlogSyncResult(posts=len(posts), quotes=total, synced_at=datetime.now(UTC))


def normalize_title(title: str) -> str:
    """For matching blog titles to logged books: drop subtitles, case and punctuation."""
    main = title.split(":")[0]
    return " ".join(re.sub(r"[^\w\s]", " ", main.lower()).split())
