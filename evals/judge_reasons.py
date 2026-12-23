"""Are the reasons true? Ragas "faithfulness" on runs saved by run_recs_eval.py.

Ragas splits each reason into small claims ("you gave X five stars") and asks a judge model
whether the reading log and the catalog entry support each one. The score is the share of
claims that are supported.

First it judges eight claims with known answers. If it gets more than one wrong, it stops,
because a judge that fails easy cases can't grade the real ones.

The judge is a paid model, but a small one, and the agent doesn't run again.
    uv run --group evals python evals/judge_reasons.py evals/runs/<file>.jsonl \
        --price-in ... --price-out ...
"""

from __future__ import annotations

import argparse
import asyncio
import json
import math
import os
import statistics
import sys
from pathlib import Path
from typing import Any

os.environ.setdefault("RAGAS_DO_NOT_TRACK", "true")  # Ragas reports usage unless told not to

import anthropic  # noqa: E402
from ragas.llms.base import llm_factory  # noqa: E402
from ragas.metrics.collections import Faithfulness  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from bookfinder.library import LoggedBook, normalize_title  # noqa: E402

CASE_LOG = [
    LoggedBook(title="Piranesi", author="Susanna Clarke", finished_on="2026-03-01", rating=5,
               genres=["Fantasy"]),
    LoggedBook(title="The Remains of the Day", author="Kazuo Ishiguro", finished_on="2025-07-12",
               rating=5, genres=["Literary Fiction"]),
    LoggedBook(title="Atomic Habits", author="James Clear", finished_on="2024-01-05", rating=2,
               genres=["Self-Help"]),
]  # fmt: skip
CASE_ENTRY = {
    "title": "Klara and the Sun", "author": "Kazuo Ishiguro", "year": 2021,
    "genres": ["Literary Fiction", "Science Fiction"],
    "description": "Klara, an Artificial Friend, a robot companion, tells the story of the "
    "family that chooses her.",
}  # fmt: skip


class Usage:
    """Adds up the judge's tokens, so its cost is reported and not guessed."""

    def __init__(self, client: anthropic.AsyncAnthropic) -> None:
        self.input = self.output = 0
        create = client.messages.create

        async def counted(*args: Any, **kwargs: Any) -> Any:
            message = await create(*args, **kwargs)
            self.input += message.usage.input_tokens
            self.output += message.usage.output_tokens
            return message

        client.messages.create = counted  # type: ignore[method-assign]


def log_lines(books: list[LoggedBook]) -> str:
    lines = []
    for b in books:
        rating = f"rated {b.rating} out of 5 stars" if b.rating else "not rated"
        genres = f", genres: {', '.join(b.genres)}" if b.genres else ""
        notes = f", reader's notes: {b.notes}" if b.notes else ""
        lines.append(
            f"- {b.title} by {b.author}, finished {b.finished_on}, {rating}{genres}{notes}"
        )
    return "The reader's log of finished books:\n" + "\n".join(lines)


def catalog_line(entry: dict[str, Any] | None) -> str:
    if entry is None:
        return "The recommended book was not found in the catalog."
    return "Catalog entry for the recommended book:\n" + json.dumps(entry, ensure_ascii=False)


async def judge(
    metric: Faithfulness, title: str, reason: str, log: str, entry: dict[str, Any] | None
) -> float | None:
    """Share of supported claims, or None when the judge gave no usable answer."""
    question = f"Why should this reader read {title}? 'You' means the reader whose log is given."
    try:
        result = await metric.ascore(
            user_input=question, response=reason, retrieved_contexts=[log, catalog_line(entry)]
        )
    except Exception as exc:  # a judge failure is not a false claim, so don't score it as 0
        print(f"judge failed on {title}: {type(exc).__name__}: {exc}")
        return None
    return None if result.value is None or math.isnan(result.value) else float(result.value)


async def judge_is_sound(metric: Faithfulness) -> bool:
    path = Path(__file__).with_name("judge_cases.jsonl")
    cases = [json.loads(line) for line in path.read_text().splitlines() if line.strip()]
    log = log_lines(CASE_LOG)
    right = 0
    for c in cases:
        score = await judge(metric, c["title"], c["reason"], log, CASE_ENTRY)
        ok = score is not None and (score == 1.0) == c["true"]
        right += ok
        if not ok:
            print(f"judge got this wrong (score {score}): {c['reason']}")
    print(f"judge check: {right} of {len(cases)} known answers right")
    return right >= len(cases) - 1


async def run(args: argparse.Namespace) -> int:
    client = anthropic.AsyncAnthropic()
    usage = Usage(client)
    # max_tokens covers the judge's thinking as well as its answer; Ragas's 1024 is too small.
    llm = llm_factory(args.judge, provider="anthropic", client=client, max_tokens=8000)
    metric = Faithfulness(llm=llm)
    if not await judge_is_sound(metric):
        print("The judge failed the known cases, so the real reasons were not graded.")
        return 1

    scores: dict[str, list[float]] = {}
    failed = 0
    for line in args.runs.read_text().splitlines():
        row = json.loads(line)
        log = log_lines([LoggedBook.model_validate(b) for b in row["history"]])
        entries = {normalize_title(h["title"]): h for s in row["searches"] for h in s["hits"]}
        for p in row["result"]["picks"]:
            entry = entries.get(normalize_title(p["title"]))
            score = await judge(metric, p["title"], p["reason"], log, entry)
            if score is None:
                failed += 1
                continue
            scores.setdefault(row["prompt"], []).append(score)
            if score < 1:  # worth reading by eye: the judge can be wrong too
                print(f"{row['prompt']} {score:.2f}  {p['title']}: {p['reason']}")
    print()
    for prompt, values in scores.items():
        full = statistics.mean(v == 1 for v in values)
        print(f"{prompt}: faithfulness {statistics.mean(values):.2f}, "
              f"{full:.0%} of {len(values)} reasons fully supported")  # fmt: skip
    cost = (usage.input * args.price_in + usage.output * args.price_out) / 1e6
    print(f"judge cost ${cost:.3f}, {failed} reasons not graded")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("runs", type=Path, help="a .jsonl file from run_recs_eval.py")
    parser.add_argument("--judge", default="claude-haiku-5-5", help="judge model")
    parser.add_argument("--price-in", type=float, required=True, help="$ per million input tokens")
    parser.add_argument("--price-out", type=float, required=True, help="$ per million output")
    return asyncio.run(run(parser.parse_args()))


if __name__ == "__main__":
    raise SystemExit(main())
