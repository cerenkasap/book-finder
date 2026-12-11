"""Retrieval eval: recall@k over a gold set. Exits 1 if below --min-recall.

Run in CI so a change that hurts search quality fails the build.
    uv run python evals/run_eval.py --k 5 --min-recall 0.6
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from bookfinder.search import SearchIndex, load_books  # noqa: E402


def recall_at_k(retrieved: list[str], relevant: set[str]) -> float:
    return len(relevant & set(retrieved)) / len(relevant)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--k", type=int, default=5)
    parser.add_argument("--min-recall", type=float, default=0.6)
    parser.add_argument("--gold", type=Path, default=ROOT / "evals" / "gold.jsonl")
    parser.add_argument("--data", type=Path, default=ROOT / "data" / "sample_books.json")
    args = parser.parse_args()

    index = SearchIndex(load_books(args.data))
    rows = [json.loads(line) for line in args.gold.read_text().splitlines() if line.strip()]

    scores = []
    for row in rows:
        ids = [book.id for book, _ in index.search(row["query"], args.k)]
        score = recall_at_k(ids, set(row["relevant"]))
        scores.append(score)
        print(f"{score:.2f}  {row['query']}")

    mean = sum(scores) / len(scores)
    print(json.dumps({"k": args.k, "queries": len(scores), "mean_recall": round(mean, 3)}))
    return 0 if mean >= args.min_recall else 1


if __name__ == "__main__":
    raise SystemExit(main())
