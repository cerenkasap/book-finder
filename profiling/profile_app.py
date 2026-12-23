"""How fast are the pages, the database calls and the Hardcover sync? Local only.

Copies the public shelf's books into an EMPTY scratch Postgres database, runs the real app
against it in this process, and times it. It never sends load to the live site: one GET to
fetch the books, then everything is local. Hardcover is faked with a fixed delay.

    uv run python profiling/profile_app.py --database-url postgresql://.../scratch
"""

from __future__ import annotations

import argparse
import asyncio
import gzip
import json
import logging
import os
import statistics
import sys
import time
from collections.abc import Callable, Generator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import httpx
import psycopg

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from bookfinder.agent.recommender import Pick, RunResult  # noqa: E402
from bookfinder.integrations.hardcover import HardcoverClient, sync  # noqa: E402
from bookfinder.shelf import build_shelf  # noqa: E402
from bookfinder.storage.picks import PostgresPickStore  # noqa: E402
from bookfinder.storage.reading_log import PostgresReadingLog  # noqa: E402
from bookfinder.storage.suggestions import PostgresSuggestionStore, SuggestionIn  # noqa: E402

real_connect = psycopg.connect


def ms(fn: Callable[[], Any], times: int = 100) -> tuple[float, float]:
    """(median, p95) in milliseconds, after a short warm-up."""
    for _ in range(5):
        fn()
    out = []
    for _ in range(times):
        start = time.perf_counter()
        fn()
        out.append((time.perf_counter() - start) * 1000)
    return statistics.median(out), statistics.quantiles(out, n=20)[-1]


def show(name: str, result: tuple[float, float]) -> None:
    print(f"  {name:<46}{result[0]:>8.1f} ms {result[1]:>8.1f} ms")


@contextmanager
def count_connects() -> Generator[list[float]]:
    """Record how long each new database connection takes to open."""
    opened: list[float] = []

    def connect(*args: Any, **kwargs: Any) -> Any:
        start = time.perf_counter()
        conn = real_connect(*args, **kwargs)
        opened.append((time.perf_counter() - start) * 1000)
        return conn

    psycopg.connect = connect  # ty: ignore[invalid-assignment]
    try:
        yield opened
    finally:
        psycopg.connect = real_connect


@contextmanager
def one_connection(url: str) -> Generator[None]:
    """What if connections were reused, as a pool does? Single-threaded use only."""
    shared = real_connect(url)

    @contextmanager
    def connect(*_: Any, **__: Any) -> Generator[Any]:
        with shared.transaction():
            yield shared

    psycopg.connect = connect  # ty: ignore[invalid-assignment]
    try:
        yield
    finally:
        psycopg.connect = real_connect
        shared.close()


def seed(url: str, shelf: dict[str, Any]) -> list[dict[str, Any]]:
    """Fill the scratch database through the real sync. Returns the fake Hardcover rows."""
    log = PostgresReadingLog(url)
    log.init_schema()
    if log.recent(1):
        raise SystemExit("--database-url already has books in it; use an empty scratch database")
    rows = [
        {
            "id": i, "rating": 4, "review_raw": None, "last_read_date": b["finished_on"],
            "updated_at": f"2026-01-01T00:{i // 60:02}:{i % 60:02}+00:00",
            "edition": {"isbn_13": f"978{i:010}"},
            "book": {
                "title": b["title"], "description": b["description"],
                "image": {"url": f"https://example.com/{i}.jpg"},
                "genres": [{"tag": g} for g in b["genres"]],
                "contributions": [{"author": {"name": b["author"]}}],
            },
        }
        for i, b in enumerate(shelf["books"], start=1)
    ]  # fmt: skip
    sync(fake_hardcover(rows, 0), log)
    suggestions = PostgresSuggestionStore(url)
    for s in shelf["suggestions"]:
        row = suggestions.add(SuggestionIn(title=s["title"], author=s["author"]))
        suggestions.set_status(row.id, "approved")
    picks = [Pick(**p) for p in shelf["picks"]]
    run = RunResult(picks=picks, **{k: v for k, v in shelf["pick_run"].items()
                                    if k in RunResult.model_fields})  # fmt: skip
    PostgresPickStore(url).replace(picks, run)
    return rows


def fake_hardcover(rows: list[dict[str, Any]], delay: float) -> HardcoverClient:
    def handler(request: httpx.Request) -> httpx.Response:
        time.sleep(delay)
        body = json.loads(request.content)
        if "me {" in body["query"]:
            return httpx.Response(200, json={"data": {"me": [{"id": 1}]}})
        v = body["variables"]
        new = [r for r in rows if r["updated_at"] > v["since"]]
        page = new[v["offset"] : v["offset"] + v["limit"]]
        return httpx.Response(200, json={"data": {"user_books": page}})

    return HardcoverClient(token="fake", transport=httpx.MockTransport(handler))


async def profile_pages(url: str) -> None:
    from bookfinder.config import settings

    # Set before main builds the app, so nothing real can be reached from here.
    settings.database_url, settings.api_key = url, None
    settings.hardcover_token = settings.ntfy_topic = settings.heartbeat_url = None
    os.environ.pop("ANTHROPIC_API_KEY", None)
    from bookfinder.main import app

    paths = ["/api/shelf", "/shelf", "/finished?limit=1000", "/me", "/search?q=calm",
             "/static/shelf.js"]  # fmt: skip
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://local") as http:

            async def timed(path: str) -> float:
                start = time.perf_counter()
                (await http.get(path)).raise_for_status()
                return (time.perf_counter() - start) * 1000

            print("\npages, one visitor at a time (median, p95)")
            for path in paths:
                for _ in range(5):
                    await timed(path)
                times = [await timed(path) for _ in range(100)]
                show(path, (statistics.median(times), statistics.quantiles(times, n=20)[-1]))
            print("\n/api/shelf with many visitors at once (median, p95)")
            for users in (1, 5, 20):
                start = time.perf_counter()
                times = []
                for _ in range(100 // users):
                    times += await asyncio.gather(*(timed("/api/shelf") for _ in range(users)))
                rate = len(times) / (time.perf_counter() - start)
                p = (statistics.median(times), statistics.quantiles(times, n=20)[-1])
                show(f"{users} at once ({rate:.0f} requests/s)", p)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0] if __doc__ else "")
    parser.add_argument("--database-url", required=True, help="an EMPTY scratch database")
    parser.add_argument("--shelf", default="https://books.cerenkasap.ca/api/shelf")
    parser.add_argument("--hardcover-ms", type=float, default=250, help="fake reply time")
    args = parser.parse_args()
    logging.disable(logging.WARNING)

    url = args.database_url
    src = args.shelf
    shelf = httpx.get(src, timeout=30).json() if src.startswith("http") else json.loads(
        Path(src).read_text())  # fmt: skip
    rows = seed(url, shelf)
    log, friends, picks = (
        PostgresReadingLog(url),
        PostgresSuggestionStore(url),
        PostgresPickStore(url),
    )

    print(f"{len(rows)} books in the scratch database\n\ninside /api/shelf (median, p95)")
    with count_connects() as opened:
        body = build_shelf(log, friends, picks)
        per_page = len(opened)
        show(f"build it all ({per_page} database connections)",
             ms(lambda: build_shelf(log, friends, picks)))  # fmt: skip
    show(
        "  open one connection", (statistics.median(opened), statistics.quantiles(opened, n=20)[-1])
    )
    show("  books: connect + query + parse", ms(lambda: log.recent(1000)))
    show("  friends' books: connect + query", ms(lambda: friends.by_status("approved")))
    show("  picks and trace: connect + 2 queries", ms(picks.latest))
    show("  turn the answer into JSON", ms(body.model_dump_json))
    with one_connection(url):
        show("build it all, connection reused", ms(lambda: build_shelf(log, friends, picks)))

    raw = body.model_dump_json().encode()
    slim = body.model_copy(update={"books": [b.model_copy(update={"description": None})
                                             for b in body.books]})  # fmt: skip
    small = slim.model_dump_json().encode()
    print("\nsize of /api/shelf (as is, gzipped)")
    print(f"  {'now':<46}{len(raw) / 1000:>8.0f} KB {len(gzip.compress(raw)) / 1000:>8.0f} KB")
    print(f"  {'without the blurbs':<46}{len(small) / 1000:>8.0f} KB "
          f"{len(gzip.compress(small)) / 1000:>8.0f} KB")  # fmt: skip

    asyncio.run(profile_pages(url))

    print(f"\nHardcover sync, pretending each reply takes {args.hardcover_ms:.0f} ms")
    client = fake_hardcover(rows, args.hardcover_ms / 1000)
    for name, full in (("routine, nothing new", False), ("full re-read of every book", True)):
        with count_connects() as opened:
            start = time.perf_counter()
            sync(client, log, full=full)
            total = (time.perf_counter() - start) * 1000
        print(f"  {name:<46}{total:>8.0f} ms, {len(opened)} database connections")
    with one_connection(url):
        start = time.perf_counter()
        sync(client, log, full=True)
        total = (time.perf_counter() - start) * 1000
    print(f"  {'full re-read, connection reused':<46}{total:>8.0f} ms")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
