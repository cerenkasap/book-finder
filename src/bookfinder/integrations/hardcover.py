"""Sync finished books from Hardcover (https://hardcover.app) over its GraphQL API.

You mark a book "Read" in the Hardcover app; this pulls it into the reading log.

How it works:
1. `me { id }` gives your user id.
2. `user_books` with status_id = 3 (Read) and updated_at > cursor, oldest first,
   paged 100 at a time. The cursor is the newest updated_at we have stored, so each
   run only fetches what changed. First run fetches the whole history.
3. Each row is upserted by Hardcover's user_book id, so edits in the app flow through.

Limits (free plan): 60 requests/min, 5,000/day. Each page is one request, so a
1,000-book history is about 11 requests and a routine sync is usually 2.

Token: a personal access token from Hardcover settings > Hardcover API, with scopes
read:me:content, read:library and read:catalog:data. Kept in BOOKFINDER_HARDCOVER_TOKEN;
never sent to the browser.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any

import httpx
from pydantic import BaseModel

from bookfinder.storage.reading_log import FinishedBookIn, ReadingLog

logger = logging.getLogger("bookfinder.integrations.hardcover")

SOURCE = "hardcover"
READ_STATUS = 3
PAGE_SIZE = 100

ME_QUERY = "query Me { me { id } }"

FINISHED_QUERY = """
query FinishedBooks($userId: Int!, $since: timestamptz!, $limit: Int!, $offset: Int!) {
  user_books(
    where: {user_id: {_eq: $userId}, status_id: {_eq: 3}, updated_at: {_gt: $since}}
    order_by: [{updated_at: asc}, {id: asc}]
    limit: $limit
    offset: $offset
  ) {
    id
    rating
    review_raw
    last_read_date
    first_read_date
    date_added
    updated_at
    edition { isbn_13 isbn_10 }
    book {
      title
      description
      image { url }
      genres: cached_tags(path: "Genre")
      contributions { author { name } }
    }
  }
}
"""

EPOCH = "1970-01-01T00:00:00Z"

# A one-time full re-read whenever the sync starts storing a new field. Incremental syncs
# only fetch rows changed on Hardcover, so without this, books synced before the field
# existed would never get it. Bump the version when adding a field. v2: genres.
FIELDS_MARKER = f"{SOURCE}:fields-v2"

# Catalog search (needs the read:catalog:data scope). Hardcover returns a search-engine
# blob in `results`; we read results.hits[].document defensively.
SEARCH_QUERY = """
query Search($q: String!, $perPage: Int!) {
  search(query: $q, query_type: "Book", per_page: $perPage, page: 1) { results }
}
"""


class CatalogBook(BaseModel):
    title: str
    author: str
    year: int | None = None
    genres: list[str] = []
    readers: int | None = None  # how many Hardcover users read it: a popularity signal
    description: str | None = None
    isbn: str | None = None
    cover_url: str | None = None  # Hardcover's image: used server-side for the spine colour only


def _catalog_book(doc: dict[str, Any]) -> CatalogBook | None:
    title = doc.get("title")
    authors = doc.get("author_names") or []
    if not title or not authors:
        return None
    desc = doc.get("description")
    isbns = [i for i in (doc.get("isbns") or []) if isinstance(i, str) and len(i) <= 20]
    image = doc.get("image")
    image_url = image.get("url") if isinstance(image, dict) else None
    return CatalogBook(
        title=title,
        author=", ".join(authors[:2]),
        year=doc.get("release_year"),
        genres=[g for g in (doc.get("genres") or []) if isinstance(g, str)][:4],
        readers=doc.get("users_read_count"),
        description=desc[:2000] if isinstance(desc, str) else None,
        isbn=isbns[0] if isbns else None,
        cover_url=image_url if isinstance(image_url, str) else None,
    )


class HardcoverError(RuntimeError):
    pass


class SyncResult(BaseModel):
    fetched: int
    created: int
    updated: int
    skipped: int


@dataclass
class HardcoverClient:
    token: str
    url: str = "https://api.hardcover.app/v1/graphql"
    timeout: float = 30.0  # Hardcover's own max query time
    transport: httpx.BaseTransport | None = None  # tests inject a mock here

    def _auth_header(self) -> str:
        # Hardcover shows tokens with a "Bearer " prefix; accept them with or without it.
        token = self.token.strip()
        return token if token.lower().startswith("bearer ") else f"Bearer {token}"

    def query(self, query: str, variables: dict[str, Any] | None = None) -> dict[str, Any]:
        with httpx.Client(timeout=self.timeout, transport=self.transport) as http:
            res = http.post(
                self.url,
                json={"query": query, "variables": variables or {}},
                headers={
                    "authorization": self._auth_header(),
                    "user-agent": "bookfinder (personal reading log sync)",
                },
            )
        if res.status_code != 200:
            raise HardcoverError(f"Hardcover API returned {res.status_code}: {res.text[:200]}")
        body = res.json()
        if body.get("errors"):
            raise HardcoverError(f"Hardcover GraphQL error: {str(body['errors'])[:300]}")
        return body["data"]

    def user_id(self) -> int:
        me = self.query(ME_QUERY)["me"]
        # Hasura exposes `me` as a list with one row.
        row = me[0] if isinstance(me, list) else me
        return int(row["id"])

    def search_books(self, query: str, limit: int = 10) -> list[CatalogBook]:
        data = self.query(SEARCH_QUERY, {"q": query, "perPage": max(1, min(limit, 25))})
        results = data["search"]["results"] or {}
        hits = results.get("hits", []) if isinstance(results, dict) else []
        books = (_catalog_book(h.get("document") or {}) for h in hits)
        return [b for b in books if b is not None]

    def finished_since(self, user_id: int, since: str) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        offset = 0
        while True:
            page = self.query(
                FINISHED_QUERY,
                {"userId": user_id, "since": since, "limit": PAGE_SIZE, "offset": offset},
            )["user_books"]
            rows.extend(page)
            if len(page) < PAGE_SIZE:
                return rows
            offset += PAGE_SIZE


def _rating(value: Any) -> int | None:
    """Hardcover ratings are 0-5 in half stars; 0 or null means unrated."""
    if value is None:
        return None
    try:
        rounded = int(Decimal(str(value)).quantize(Decimal(1), rounding=ROUND_HALF_UP))
    except InvalidOperation:
        return None
    return rounded if 1 <= rounded <= 5 else None


def _genres(value: Any, limit: int = 3) -> list[str]:
    """cached_tags(path: "Genre") is a list of {"tag": "Fiction", ...}, most-voted first.

    Also accepts the whole cached_tags object ({"Genre": [...], "Mood": [...]}), in case
    the path argument is ever ignored.
    """
    if isinstance(value, dict):
        value = value.get("Genre")
    out: list[str] = []
    for item in value or []:
        name = item.get("tag") if isinstance(item, dict) else item
        if isinstance(name, str) and name.strip() and name.strip() not in out:
            out.append(name.strip()[:40])
        if len(out) == limit:
            break
    return out


def to_finished_book(row: dict[str, Any]) -> FinishedBookIn | None:
    """Map one user_books row. Returns None if it lacks a title, author or any date."""
    book = row.get("book") or {}
    title = (book.get("title") or "").strip()
    authors = [
        c["author"]["name"]
        for c in book.get("contributions") or []
        if c.get("author") and c["author"].get("name")
    ]
    raw_date = row.get("last_read_date") or row.get("first_read_date") or row.get("date_added")
    if not title or not authors or not raw_date:
        return None
    edition = row.get("edition") or {}
    isbn = edition.get("isbn_13") or edition.get("isbn_10")
    notes = (row.get("review_raw") or "").strip() or None
    return FinishedBookIn(
        title=title[:300],
        author=", ".join(authors)[:200],
        finished_on=date.fromisoformat(raw_date[:10]),
        rating=_rating(row.get("rating")),
        notes=notes[:2000] if notes else None,
        isbn=isbn if isbn and len(isbn) <= 20 else None,
        source="hardcover",
        hardcover_id=int(row["id"]),
        description=book.get("description"),
        cover_url=(book.get("image") or {}).get("url"),
        genres=_genres(book.get("genres")),
    )


def sync(client: HardcoverClient, log: ReadingLog, *, full: bool = False) -> SyncResult:
    """full=True ignores the cursor and re-reads everything (e.g. after adding a column)."""
    backfill = log.get_cursor(FIELDS_MARKER) is None
    cursor = None if full or backfill else log.get_cursor(SOURCE)
    since = cursor.isoformat() if cursor else EPOCH
    rows = client.finished_since(client.user_id(), since)
    created = updated = skipped = 0
    for row in rows:
        book = to_finished_book(row)
        if book is None:
            skipped += 1
        elif log.upsert_synced(book):
            created += 1
        else:
            updated += 1
    # Every row is newer than the cursor (the query filters on it), so the max is the new
    # cursor. Advance it only after all rows are stored, so a crash mid-sync retries them.
    newest = max((datetime.fromisoformat(r["updated_at"]) for r in rows), default=None)
    if newest is not None:
        log.set_cursor(SOURCE, newest)
    if backfill:
        log.set_cursor(FIELDS_MARKER, datetime.now(UTC))
    result = SyncResult(fetched=len(rows), created=created, updated=updated, skipped=skipped)
    logger.info("hardcover sync %s", result.model_dump())
    return result


def ping_heartbeat(url: str | None, result: SyncResult) -> None:
    """Tell Uptime Kuma the sync ran. Never let monitoring break the sync itself."""
    if not url:
        return
    try:
        httpx.get(url, params={"status": "up", "msg": f"synced {result.fetched}"}, timeout=10)
    except httpx.HTTPError as exc:
        logger.warning("heartbeat ping failed: %s", exc)
