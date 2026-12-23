# Evals: what was measured, and what it does not show

## Recommender eval

The recommender has no single right answer, so one score can't grade it. The eval asks four
smaller questions, each with the cheapest tool that can answer it:

| Question | How it is answered | Cost |
|---|---|---|
| Did it follow the rules? | Code: 5 picks, none already read, no repeated author, each pick seen in the catalog, each reason names a book from my log | free |
| Did it explore? | Code: catalog searches that aren't just looking up a title it already had in mind | free |
| Are the reasons true? | Ragas faithfulness: a small judge model checks every claim against my log and the catalog entry | cents |
| Does it match what I read next? | Code: title, author and genre overlap with hidden books. Reported, not used to choose a prompt (see below) | free |

`evals/run_recs_eval.py` hides 10 books at a time, in 4 different windows of my history, and
runs every prompt on the same windows, so prompts are compared pair by pair. The agent runs
are the expensive part, so each one is saved, and scoring it again is free. A spending
limit is required. `evals/judge_reasons.py` then grades the saved reasons.

**Status: v4 of the prompt is written but not measured yet, so v3 is still live.** The first
paid comparison is 8 runs of Sonnet 5.6 plus the judge. At the $0.11 to $0.15 a run seen
before prompt caching that is about $1 to $1.30, and caching should bring it under $1.

### Where Ragas fits, and where it doesn't

Ragas is built mainly for question answering over documents, so I checked each metric group
against this agent (version 0.4.4) instead of running all of them:

| Ragas metric | Used? | Why |
|---|---|---|
| Faithfulness | yes | "You gave X five stars" is a factual claim, and my log can prove it wrong |
| Tool call accuracy and F1 | no | They need the one correct list of tool calls. Many different searches lead to good picks |
| Agent goal accuracy | no | It asks whether the goal was reached. Code already checks that 5 valid picks came back |
| Context precision and recall | no | They need labels for which catalog results were the right ones, and nobody has those |
| Topic adherence | no | The agent can't chat, so it can't drift off topic |

The judge is tested before it is trusted: it first grades eight claims with known answers and
stops if it gets more than one wrong. A judge error is counted apart, never as a false claim.
One known limit: a soft claim such as "this will scratch the same itch" can't be proved from
the log, so scores below 1 are normal. The comparison between prompts matters, not the level.

### Can a genre score choose the better prompt? No

Genre overlap was my planned fix for the strict title match. I tested the score first on a
case with a known answer (`evals/check_genre_signal.py`, free): my real last 20 books should
predict my next 10 better than 20 random books from my own log.

They do, but barely: over 13 windows the overlap was 0.50 for real history and 0.45 for
random history, and real history won 68% of the time, where 50% is a coin flip. A
score that weak would mostly report noise, so it is shown and not used to pick a winner.
Two reasons: my taste is broad and fairly stable, and 46 of my 172 books have no genre.

### What the live trace suggested, and what v4 changes

In the live run of 2026-12-22 all 8 catalog searches were for titles the agent already had in
mind. The prompt asks it to search by theme, so the catalog was only confirming famous books.
v4 changes three lines: search by theme before titles, pick only books the catalog returned,
and claim only what the tools showed. The checks "open searches", "in catalog" and
faithfulness measure exactly those.

v4 goes live only if those improve and no rule check gets worse. With 20 picks per prompt,
only large differences mean anything; small ones need more runs.

## First backtest (2026-12-22)

The first version hid only my last 10 books and counted title and author matches.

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

**Next:** the eval above replaces this one. About 60k input tokens per run is mostly the tool loop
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
