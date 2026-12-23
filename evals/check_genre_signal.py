"""Can a genre score tell good picks from bad ones? Free: it only reads the public shelf.

Before steering prompts with "do the picks share genres with what I read next?", test the
score on a case with a known answer. My real last 20 books should predict my next 10 better
than 20 random books from my log do. If they barely do, the score is too weak to choose
between two prompts.
    uv run python evals/check_genre_signal.py --api https://books.cerenkasap.ca
"""

from __future__ import annotations

import argparse
import random
import statistics
import sys
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "evals"))

from bookfinder.library import LoggedBook  # noqa: E402
from recs_metrics import cosine, genre_profile, windows  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--api", default="http://127.0.0.1:8000")
    parser.add_argument("--hidden", type=int, default=10)
    parser.add_argument("--recent", type=int, default=20, help="books of real recent history")
    parser.add_argument("--samples", type=int, default=500, help="random histories per window")
    args = parser.parse_args()

    res = httpx.get(f"{args.api.rstrip('/')}/api/shelf", timeout=30)
    res.raise_for_status()
    books = [LoggedBook.model_validate(b) for b in res.json()["books"]]
    books.sort(key=lambda b: b.finished_on)
    rng = random.Random(0)  # fixed seed: the same answer every time

    real, chance, beats = [], [], []
    for history, hidden in windows(books, count=100, size=args.hidden):
        target = genre_profile(b.genres for b in hidden)
        score = cosine(genre_profile(b.genres for b in history[-args.recent :]), target)
        hidden_ids = {id(b) for b in hidden}
        others = [b for b in books if id(b) not in hidden_ids]
        random_scores = [
            cosine(genre_profile(b.genres for b in rng.sample(others, args.recent)), target)
            for _ in range(args.samples)
        ]
        usable = [s for s in random_scores if s is not None]
        if score is None or not usable:
            continue
        real.append(score)
        chance.append(statistics.mean(usable))
        beats.append(statistics.mean(score > s for s in usable))
        print(f"{hidden[0].finished_on} to {hidden[-1].finished_on}: real {score:.2f}  "
              f"random {chance[-1]:.2f}  beats {beats[-1]:.0%} of random")  # fmt: skip
    if not real:
        print("Not enough books with genres")
        return 1
    print(f"\n{len(real)} windows: real history {statistics.mean(real):.2f}, "
          f"random history {statistics.mean(chance):.2f}, beats random "
          f"{statistics.mean(beats):.0%} of the time (50% = no signal)")  # fmt: skip
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
