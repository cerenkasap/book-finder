"""Where do the recommender's tokens, time and dollars go? Costs nothing to run.

Runs that recorded each request are shown as they were. For an older run it takes the trace
from the public shelf ("How Claude picked these"), plays the same
tool calls back through the real recommend() loop with a scripted Claude, and weighs every
request. No model is called and Hardcover is not called.

What is real: the prompt, the tool definitions, the tool calls and the run's total tokens,
output tokens and seconds. What is estimated: how the calls were grouped into requests (the
saved trace doesn't say), the text of the catalog results (the trace keeps counts, not
text), and so the split of the real total between steps. Notes are private, so they are
missing here, which makes the reading-history share a low estimate.

    uv run python profiling/profile_agent.py --price-in 2 --price-out 10 \
        --price-cache-write 2.5 --price-cache-read 0.1
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from collections import Counter
from pathlib import Path
from typing import Any

import httpx

ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT / "src"), str(ROOT / "tests")]

from bookfinder.agent.recommender import recommend  # noqa: E402
from bookfinder.integrations.hardcover import CatalogBook  # noqa: E402
from bookfinder.library import LoggedBook  # noqa: E402
from bookfinder.metrics import estimate_cost  # noqa: E402
from fakes import message, scripted_claude  # noqa: E402  # ty: ignore[unresolved-import]

LOOKUPS = ("reading_stats", "reading_history", "friends_suggestions")


def load_shelf(source: str) -> dict[str, Any]:
    if source.startswith("http"):
        return httpx.get(source, timeout=30).raise_for_status().json()
    return json.loads(Path(source).read_text())


def tool_input(step: dict[str, str]) -> dict[str, Any]:
    """Turn a step's words back into the tool's input."""
    asked = step["asked"]
    if step["tool"] in ("search_catalog", "search_my_books"):
        return {"query": asked}
    out: dict[str, Any] = {}
    if m := re.search(r"year (\d{4})", asked):
        out["year"] = int(m[1])
    if m := re.search(r"genre ([^,]+)", asked):
        out["genre"] = m[1]
    if m := re.search(r"rated (\d)\+", asked):
        out["min_rating"] = int(m[1])
    return out


def group_into_turns(steps: list[dict[str, str]], split: int = 0) -> list[list[dict[str, str]]]:
    """Assume calls of the same kind in a row were sent together: read the log, search the
    catalog, check the candidates. ``split`` puts that many of the first calls in a request
    of their own, to test how much the answer depends on this guess."""
    turns: list[list[dict[str, str]]] = []
    last = None
    for s in steps:
        kind = "lookups" if s["tool"] in LOOKUPS else s["tool"]
        if kind != last:
            turns.append([])
        turns[-1].append(s)
        last = kind
    head = turns[0]
    return [[s] for s in head[:split]] + [t for t in (head[split:], *turns[1:]) if t]


class ReplayCatalog:
    """Returns as many hits as the real search did, with real blurbs of a typical length."""

    def __init__(self, steps: list[dict[str, str]], books: list[dict[str, Any]]) -> None:
        self.hits = {
            s["asked"]: int(m[1]) if (m := re.match(r"(\d+) found", s["found"])) else 0
            for s in steps
            if s["tool"] == "search_catalog"
        }
        self.books = [b for b in books if b["description"]]

    def search_books(self, query: str, limit: int = 10) -> list[CatalogBook]:
        return [
            CatalogBook(title=b["title"], author=b["author"], year=2020, readers=1000,
                        genres=b["genres"], description=b["description"])
            for b in self.books[: self.hits[query]]
        ]  # fmt: skip


def replay(
    shelf: dict[str, Any], split: int = 0
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Run the real agent loop over the recorded steps.

    Returns the request bodies and Claude's scripted replies. The SDK sends only the new
    messages each time (a "message thread") and the API adds the earlier ones back, so
    the whole conversation is still read, and billed, on every request.
    """
    steps = shelf["pick_run"]["steps"]
    turns = [
        message(
            [
                {"type": "tool_use", "id": f"t{i}_{j}", "name": s["tool"], "input": tool_input(s)}
                for j, s in enumerate(turn)
            ],
            "tool_use",
        )
        for i, turn in enumerate(group_into_turns(steps, split))
    ]
    final = json.dumps({"picks": shelf["picks"]})
    turns.append(message([{"type": "text", "text": final}], "end_turn"))

    # Ratings are private; give five stars to as many books as the real run saw.
    fives = next((int(s["found"].split()[0]) for s in steps if s["asked"] == "rated 5+"), 0)
    no_genres = any("top genres: none" in s["found"] for s in steps)
    books = [
        LoggedBook(title=b["title"], author=b["author"], finished_on=b["finished_on"],
                   rating=5 if i < fives else 4, genres=[] if no_genres else b["genres"])
        for i, b in enumerate(shelf["books"])
    ]  # fmt: skip
    friends = [{"title": s["title"], "author": s["author"]} for s in shelf["suggestions"]]
    requests: list[dict[str, Any]] = []
    recommend(
        scripted_claude(turns, requests), books, friends, ReplayCatalog(steps, shelf["books"])
    )
    return [r["body"] for r in requests], turns


def show_recorded(run: dict[str, Any], args: argparse.Namespace) -> None:
    print("request   read   from cache   stored   written   Claude   tools      cost   tools used")
    total = 0.0
    for i, r in enumerate(run["requests"], start=1):
        cost = estimate_cost(
            r["input_tokens"], r["output_tokens"], args.price_in, args.price_out,
            cache_read_tokens=r["cache_read_tokens"], cache_write_tokens=r["cache_write_tokens"],
            cache_read_price_per_million=args.price_cache_read,
            cache_write_price_per_million=args.price_cache_write,
        )  # fmt: skip
        total += cost or 0
        used = ", ".join(f"{n} x{k}" for n, k in Counter(r["tools"]).items()) or "writes the picks"
        print(f"{i:>7} {r['input_tokens']:>6} {r['cache_read_tokens']:>12} "
              f"{r['cache_write_tokens']:>8} {r['output_tokens']:>9} {r['model_seconds']:>7.1f}s "
              f"{r['tool_seconds']:>6.1f}s   ${cost:.4f}   {used}")  # fmt: skip
    plain = estimate_cost(run["input_tokens"], run["output_tokens"], args.price_in, args.price_out)
    print(f"total ${total:.4f}; the same tokens without caching ${plain:.4f}")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0] if __doc__ else "")
    parser.add_argument("--shelf", default="https://books.cerenkasap.ca/api/shelf")
    for name in ("in", "out", "cache-write", "cache-read"):
        parser.add_argument(f"--price-{name}", type=float, required=True, help="$ per M tokens")
    parser.add_argument("--split", type=int, default=0, help="first N calls sent one at a time")
    args = parser.parse_args()

    shelf = load_shelf(args.shelf)
    run = shelf["pick_run"]
    if run.get("requests"):  # newer runs record every request, so nothing needs estimating
        show_recorded(run, args)
        return 0
    bodies, replies = replay(shelf, args.split)
    n = len(bodies)

    # Every part of the conversation, and the request that first carried it.
    first = bodies[0]
    fixed = {k: first[k] for k in ("system", "tools", "output_config")}
    parts: list[tuple[str, int, int]] = [  # (name, first request, characters)
        ("prompt + tool definitions", 0, len(json.dumps(fixed))),
        ("the question", 0, len(json.dumps(first["messages"]))),
    ]
    names = {b["id"]: b["name"] for r in replies for b in r["content"] if b["type"] == "tool_use"}
    for i, body in enumerate(bodies[1:], start=1):
        assert body["thread"]["type"] == "continue", "expected only the new messages"
        for block in body["messages"][0]["content"]:
            text = block["content"]
            text = text if isinstance(text, str) else "".join(b["text"] for b in text)
            parts.append((names[block["tool_use_id"]], i, len(text)))

    # Claude's own output (tool calls and thinking) is read again too. The real output count
    # is split by the size of each reply.
    sizes = [len(json.dumps(r["content"])) for r in replies]
    output = [run["output_tokens"] * s / sum(sizes) for s in sizes]

    # One unknown, characters per token, solved so the replay adds up to the real total.
    resent = sum(output[i] * (n - 1 - i) for i in range(n - 1))
    chars = sum(c * (n - r) for _, r, c in parts)
    ratio = chars / (run["input_tokens"] - resent)
    print(f"last run: {run['tool_calls']} tool calls, {run['input_tokens']:,} tokens in, "
          f"{run['output_tokens']:,} out, {run['seconds']} s")  # fmt: skip
    print(f"replayed as {n} requests; {ratio:.2f} characters per token fits the real total\n")

    new = [sum(c / ratio for _, r, c in parts if r == i) for i in range(n)]
    for i in range(1, n):
        new[i] += output[i - 1]
    size = [sum(new[: i + 1]) for i in range(n)]

    def usd(tokens: float, price: float) -> float:
        return tokens * price / 1e6

    print("request   read   of which new   written   cost now   with caching")
    now = cached = 0.0
    for i in range(n):
        out = usd(output[i], args.price_out)
        a = usd(size[i], args.price_in) + out
        old = size[i - 1] if i else 0
        b = usd(new[i], args.price_cache_write) + usd(old, args.price_cache_read) + out
        now, cached = now + a, cached + b
        print(f"{i + 1:>7} {size[i]:>6.0f} {new[i]:>14.0f} {output[i]:>9.0f}   ${a:.4f}   ${b:.4f}")
    print(
        f"  total {sum(size):>6.0f} {sum(new):>14.0f} {sum(output):>9.0f}   ${now:.4f}"
        f"   ${cached:.4f}  ({1 - cached / now:.0%} less)\n"
    )

    print("what the input tokens are (each part counts once per request that reads it)")
    totals: Counter[str] = Counter({"Claude's own earlier output": round(resent)})
    for name, r, c in parts:
        totals[name] += round(c / ratio * (n - r))
    for name, t in totals.most_common():
        print(f"  {name:<28}{t:>7} {t / run['input_tokens']:>5.0%}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
