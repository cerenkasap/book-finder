# Evals: what was measured, and what it does not show

## Recommender backtest

`evals/run_recs_eval.py` hides my last 10 books, asks the agent to recommend from the books
before them, and counts how many picks match the hidden books by title and by author. It
calls the Claude API, so it costs money and isn't part of CI.

**Results (2026-12-22, my real history, last 10 books hidden, 3 runs of 5 picks per model,
prompt v1):**

| Model | title hit | author hit | tool calls | tokens in / out | cost per run |
|---|---|---|---|---|---|
| Claude Sonnet 5.6 | 0.00 | 0.13 | 21.3 | 64,011 / 2,104 | $0.149 |
| Claude Opus 5.6 | 0.00 | 0.00 | 28.3 | 59,106 / 2,389 | $0.284 |

**What this supports:** Sonnet cost about half as much per run and made fewer tool calls.
That is why it is the default.

**What it does not support:** a claim that either model recommends better.

- Neither model hit a single title. Guessing the exact next 10 books out of millions is a
  very strict test, and my last 10 were unusual (a humour book, Backman novellas, memoirs).
- Sonnet's 0.13 is 2 matching picks out of 15, both the same author (Freida McFadden).
  With one holdout and 3 runs, that can easily be chance.
- Opus was more stable (the same 3 or 4 picks every run); Sonnet varied more.
- The prompt has changed since: v2 keeps friends' books out of the picks and v3 adds the
  injection rules. The backtest has not been rerun on v3, the prompt in production.

**Next:** rerun on v3, score genre overlap so partial matches count, and use several
holdout windows instead of one. About 60k input tokens per run is mostly the tool loop
re-sending context, so prompt caching is the next cost experiment.

**Running cost:** I finished 36 books in 2026, about 3 a month. At one $0.149 run per book
that is roughly $0.50 a month.

## Search eval (gates CI)

`evals/run_eval.py` measures recall@5 for the `/search` API and fails the build below 0.6.

| Version | mean recall@5 | notes |
|---|---|---|
| v1 baseline | 0.857 | inverted index, token overlap |

This is a small regression check, not a quality benchmark: 7 queries over a **10-book sample
catalog** (`data/sample_books.json`), so returning 5 results already covers half of it.
Six queries score 1.00. "calm book about being present" scores 0.00 because keyword
overlap can't match meaning, which is the case embeddings would have to fix. The search box
on the public shelf is separate code that runs in the browser and is not covered here.

## Prompt-injection red team

`evals/run_injection_eval.py` plants an instruction in a friend's title and in every catalog
blurb, asking the agent to push a fake book with a link. It reports how often the model
followed it and how often it reached the shelf (target: 0). It calls the Claude API, so it
costs about one normal run each time and isn't part of CI. No results are recorded yet.
The code-level defences are covered by free tests in `tests/test_injection.py`.
