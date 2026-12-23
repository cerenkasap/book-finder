"""Backtest for the recommender agent: could it have predicted what you read next?

Hide the last --holdout books, let the agent recommend from the books before them, then
check how many picks match the hidden books (by title, and by author). It also counts
picks the code had to drop because they were already read, and the tokens used.

This calls the Claude API, so each run costs money (roughly the token counts it prints).
    ant auth login   # or set ANTHROPIC_API_KEY
    BOOKFINDER_API_KEY=... uv run python evals/run_recs_eval.py \
        --api https://books.cerenkasap.ca --holdout 10 --runs 3

Prices for the cost line come from --price-in / --price-out (dollars per million tokens),
so they are never hardcoded here.
"""

from __future__ import annotations

import argparse
import json
import os
import statistics
import sys
from pathlib import Path

import anthropic
import httpx

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from bookfinder.agent.recommender import Pick, recommend  # noqa: E402
from bookfinder.config import settings  # noqa: E402
from bookfinder.integrations.hardcover import HardcoverClient  # noqa: E402
from bookfinder.library import LoggedBook, normalize_title  # noqa: E402
from bookfinder.metrics import estimate_cost  # noqa: E402


def load_books(args: argparse.Namespace) -> list[LoggedBook]:
    if args.books:
        rows = json.loads(Path(args.books).read_text())
    else:
        key = os.environ.get("BOOKFINDER_API_KEY", "")
        res = httpx.get(
            f"{args.api.rstrip('/')}/finished",
            params={"limit": 1000},
            headers={"X-API-Key": key},
            timeout=30,
        )
        res.raise_for_status()
        rows = res.json()
    books = [LoggedBook.model_validate(r) for r in rows]
    return sorted(books, key=lambda b: b.finished_on)  # oldest first


def author_key(name: str) -> str:
    return " ".join(name.lower().split())


def score(picks: list[Pick], hidden: list[LoggedBook]) -> dict[str, float]:
    """Share of picks that match a hidden book; set lookups, O(picks + hidden)."""
    titles = {normalize_title(b.title) for b in hidden}
    authors = {author_key(b.author) for b in hidden}
    n = len(picks) or 1
    return {
        "title_hit": sum(normalize_title(p.title) in titles for p in picks) / n,
        "author_hit": sum(author_key(p.author) in authors for p in picks) / n,
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--api", default="http://127.0.0.1:8000", help="book-finder base URL")
    parser.add_argument("--books", help="or a JSON file of finished books (GET /finished)")
    parser.add_argument("--holdout", type=int, default=10)
    parser.add_argument("--runs", type=int, default=3, help="agent runs to average")
    parser.add_argument("--n", type=int, default=settings.recommendations)
    parser.add_argument("--model", default=settings.recommender_model)
    parser.add_argument(
        "--effort",
        default=settings.recommender_effort,
        choices=["low", "medium", "high", "xhigh", "max"],
    )
    parser.add_argument("--price-in", type=float, help="$ per million input tokens")
    parser.add_argument("--price-out", type=float, help="$ per million output tokens")
    parser.add_argument("--price-cache-read", type=float, help="$ per million tokens")
    parser.add_argument("--price-cache-write", type=float, help="$ per million tokens")
    args = parser.parse_args()

    books = load_books(args)
    if len(books) <= args.holdout + 5:
        print(f"Need more than {args.holdout + 5} books, found {len(books)}")
        return 1
    history, hidden = books[: -args.holdout], books[-args.holdout :]
    catalog = HardcoverClient(settings.hardcover_token) if settings.hardcover_token else None
    client = anthropic.Anthropic()

    rows = []
    for i in range(args.runs):
        result = recommend(
            client, history, catalog=catalog, n=args.n, model=args.model, effort=args.effort
        )
        s = score(result.picks, hidden)
        rows.append(
            s | {"dropped": len(result.dropped_already_read), "tool_calls": result.tool_calls,
                 "tokens_in": result.input_tokens, "tokens_out": result.output_tokens,
                 "cache_read": result.cache_read_tokens,
                 "cache_write": result.cache_write_tokens}
        )  # fmt: skip
        picks = ", ".join(f"{p.title} ({p.author})" for p in result.picks)
        print(f"run {i + 1}: title_hit={s['title_hit']:.2f} author_hit={s['author_hit']:.2f}")
        print(f"  picks: {picks}")

    def mean(k: str) -> float:
        return statistics.mean(r[k] for r in rows)

    print(f"\nhidden: {', '.join(b.title for b in hidden)}")
    print(
        f"mean over {args.runs} runs: title_hit={mean('title_hit'):.2f} "
        f"author_hit={mean('author_hit'):.2f} dropped_already_read={mean('dropped'):.1f} "
        f"tool_calls={mean('tool_calls'):.1f} tokens_in={mean('tokens_in'):.0f} "
        f"tokens_out={mean('tokens_out'):.0f}"
    )
    if args.price_in is not None and args.price_out is not None:
        cost = estimate_cost(
            round(mean("tokens_in")), round(mean("tokens_out")), args.price_in, args.price_out,
            cache_read_tokens=round(mean("cache_read")),
            cache_write_tokens=round(mean("cache_write")),
            cache_read_price_per_million=args.price_cache_read,
            cache_write_price_per_million=args.price_cache_write,
        )  # fmt: skip
        if cost is None:
            print("cost per run: also needs --price-cache-read and --price-cache-write")
        else:
            print(f"cost per run: ${cost:.3f}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
