"""Compare recommender prompts (or models) on my own reading history.

For each window, hide 10 books, let the agent recommend from the books before them, and
score the picks with the free checks in recs_metrics.py. Every prompt sees the same
windows, so differences are compared pair by pair.

This calls the Claude API, so it costs money. --max-cost stops before the next run could go
over the limit. Runs are saved to evals/runs/, so scoring them again costs nothing. If a
comparison is interrupted, pass the same file to --out: finished runs are kept, not repaid.
    ant auth login   # or set ANTHROPIC_API_KEY
    BOOKFINDER_API_KEY=... uv run python evals/run_recs_eval.py \
        --api https://books.cerenkasap.ca --prompts recommender_v3 recommender_v4 \
        --price-in ... --price-out ... --price-cache-read ... --price-cache-write ... \
        --max-cost 1.30

Prices are dollars per million tokens and are never hardcoded here.
"""

from __future__ import annotations

import argparse
import json
import os
import statistics
import sys
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import anthropic
import httpx

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "evals"))

from bookfinder.agent.recommender import Catalog, recommend  # noqa: E402
from bookfinder.config import settings  # noqa: E402
from bookfinder.integrations.hardcover import CatalogBook, HardcoverClient  # noqa: E402
from bookfinder.library import LoggedBook  # noqa: E402
from bookfinder.metrics import estimate_cost  # noqa: E402
from recs_metrics import score_run, windows  # noqa: E402

MAX_ERRORS = 2  # a failed run still costs money we can't see, so give up early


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


class RecordingCatalog:
    """The real catalog, keeping every query and result so the run can be checked later."""

    def __init__(self, inner: Catalog) -> None:
        self.inner = inner
        self.searches: list[tuple[str, list[CatalogBook]]] = []

    def search_books(self, query: str, limit: int = 10) -> list[CatalogBook]:
        hits = self.inner.search_books(query, limit)
        self.searches.append((query, hits))
        return hits


def run_once(
    client: anthropic.Anthropic,
    inner: Catalog,
    history: Sequence[LoggedBook],
    hidden: Sequence[LoggedBook],
    args: argparse.Namespace,
    prompt: str,
) -> dict[str, Any]:
    """One agent run and its scores, as a JSON-ready row."""
    catalog = RecordingCatalog(inner)
    result = recommend(
        client, history, catalog=catalog, n=args.n, model=args.model, effort=args.effort,
        prompt=prompt, fallbacks=False,  # a fallback model would answer for the one we test
    )  # fmt: skip
    scores = score_run(
        result.picks, history, hidden, catalog.searches, len(result.dropped_already_read), args.n
    )
    cost = estimate_cost(
        result.input_tokens, result.output_tokens, args.price_in, args.price_out,
        cache_read_tokens=result.cache_read_tokens, cache_write_tokens=result.cache_write_tokens,
        cache_read_price_per_million=args.price_cache_read,
        cache_write_price_per_million=args.price_cache_write,
    )  # fmt: skip
    assert cost is not None  # all four prices are required, so the cost is always known
    return {
        "prompt": prompt,
        "model": result.model,
        "scores": scores,
        "cost_usd": round(cost, 4),
        "result": result.model_dump(),
        "searches": [
            {"query": q, "hits": [h.model_dump(exclude={"cover_url", "isbn"}) for h in hits]}
            for q, hits in catalog.searches
        ],
        "history": [b.model_dump() for b in history],
        "hidden": [b.title for b in hidden],
    }


def finished_runs(
    out: Path, splits: Sequence[tuple[Sequence[LoggedBook], Sequence[LoggedBook]]]
) -> list[dict[str, Any]]:
    """Runs already saved in this file, so an interrupted comparison can carry on.

    A book logged since then moves every window, and old and new runs would no longer be a
    fair pair, so that is an error and not a silent mix.
    """
    if not out.exists():
        return []
    rows = []
    for number, line in enumerate(out.read_text().splitlines(), start=1):
        try:
            rows.append(json.loads(line))
        except json.JSONDecodeError:
            raise SystemExit(f"{out} line {number} is cut off: remove it, then resume") from None
    for r in rows:
        w = r["window"]
        if w >= len(splits) or r["hidden"] != [b.title for b in splits[w][1]]:
            raise SystemExit(f"{out} used a different reading log or windows: can't continue it")
    return rows


def mean(values: Sequence[float | None]) -> float | None:
    known = [v for v in values if v is not None]
    return statistics.mean(known) if known else None


def summarize(rows: Sequence[dict[str, Any]], prompts: Sequence[str]) -> str:
    """One line per check: the mean for each prompt, then a pair-by-pair comparison of the
    first and last prompt over the windows both of them finished."""
    by_key = {(r["prompt"], r["window"], r["rep"]): r for r in rows}
    first, last = prompts[0], prompts[-1]
    pairs = [
        (r, by_key[last, w, i])
        for (p, w, i), r in by_key.items()
        if p == first and first != last and (last, w, i) in by_key
    ]
    lines = ["check".ljust(20) + "".join(p.rjust(18) for p in prompts) + "   pairs up/down/same"]
    checks = list(rows[0]["scores"]) if rows else []
    for name in checks:
        cells = []
        for p in prompts:
            m = mean([r["scores"][name] for r in rows if r["prompt"] == p])
            cells.append(("n/a" if m is None else f"{m:.2f}").rjust(18))
        both = [(a["scores"][name], b["scores"][name]) for a, b in pairs]
        known = [(a, b) for a, b in both if a is not None and b is not None]
        up, down = sum(b > a for a, b in known), sum(b < a for a, b in known)
        lines.append(name.ljust(20) + "".join(cells) + f"   {up}/{down}/{len(known) - up - down}")
    for p in prompts:
        mine = [r for r in rows if r["prompt"] == p]
        if mine:
            cost = statistics.mean(r["cost_usd"] for r in mine)
            calls = statistics.mean(r["result"]["tool_calls"] for r in mine)
            lines.append(f"{p}: {len(mine)} runs, ${cost:.3f} and {calls:.1f} tool calls a run")
    return "\n".join(lines)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--api", default="http://127.0.0.1:8000", help="book-finder base URL")
    parser.add_argument("--books", help="or a JSON file of finished books (GET /finished)")
    parser.add_argument("--prompts", nargs="+", default=[settings.recommender_prompt])
    parser.add_argument("--windows", type=int, default=4, help="holdout windows, newest first")
    parser.add_argument("--holdout", type=int, default=10, help="books hidden in each window")
    parser.add_argument("--runs", type=int, default=1, help="runs per prompt and window")
    parser.add_argument("--n", type=int, default=settings.recommendations)
    parser.add_argument("--model", default=settings.recommender_model)
    parser.add_argument(
        "--effort",
        default=settings.recommender_effort,
        choices=["low", "medium", "high", "xhigh", "max"],
    )
    parser.add_argument("--price-in", type=float, required=True, help="$ per million input tokens")
    parser.add_argument("--price-out", type=float, required=True, help="$ per million output")
    parser.add_argument("--price-cache-read", type=float, required=True, help="$ per million")
    parser.add_argument("--price-cache-write", type=float, required=True, help="$ per million")
    parser.add_argument("--max-cost", type=float, required=True, help="stop before this many $")
    parser.add_argument("--out", type=Path, help="new file, or one to continue")
    args = parser.parse_args()

    if not settings.hardcover_token:
        print("Needs BOOKFINDER_HARDCOVER_TOKEN: without the catalog this isn't the real agent")
        return 1
    splits = windows(load_books(args), args.windows, args.holdout)
    if not splits:
        print("Not enough books for one window")
        return 1
    inner = HardcoverClient(settings.hardcover_token)
    client = anthropic.Anthropic()
    out = args.out or ROOT / "evals" / "runs" / f"{datetime.now(UTC):%Y%m%d-%H%M%S}.jsonl"
    out.parent.mkdir(parents=True, exist_ok=True)

    rows = finished_runs(out, splits)
    done = {(r["rep"], r["window"], r["prompt"]) for r in rows}
    if rows:
        print(f"continuing {out}: {len(rows)} runs already done")
    errors = 0
    # Prompts take turns inside each window, so stopping early still leaves fair pairs.
    plan = [(i, w, p) for i in range(args.runs) for w in range(len(splits)) for p in args.prompts]
    for rep, w, prompt in plan:
        if (rep, w, prompt) in done:
            continue
        spent = sum(r["cost_usd"] for r in rows)
        priciest = max((r["cost_usd"] for r in rows), default=0.0)
        if spent + priciest > args.max_cost:
            print(f"stopping at ${spent:.2f}: another run could pass ${args.max_cost:.2f}")
            break
        history, hidden = splits[w]
        try:
            row = run_once(client, inner, history, hidden, args, prompt)
        except Exception as exc:  # a crash is not a bad score, so it is counted separately
            errors += 1
            print(f"window {w + 1} {prompt}: failed, not scored: {type(exc).__name__}: {exc}")
            if errors >= MAX_ERRORS:
                print("too many failures, stopping")
                break
            continue
        row |= {"window": w, "rep": rep}
        rows.append(row)
        with out.open("a") as f:  # saved run by run, so a crash can't lose paid work
            f.write(json.dumps(row) + "\n")
        picks = "; ".join(p["title"] for p in row["result"]["picks"])
        print(f"window {w + 1} {prompt}: ${row['cost_usd']:.3f}  {picks}")

    if not rows:
        return 1
    print("\n" + summarize(rows, args.prompts))
    print(f"\ntotal ${sum(r['cost_usd'] for r in rows):.2f}, {errors} failed. Saved to {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
