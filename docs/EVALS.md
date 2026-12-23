# Evals: what was measured, and what it does not show

## Recommender eval

The recommender has no single right answer, so one score can't grade it. The eval asks four
smaller questions, each with the cheapest tool that can answer it:

| Question | How it is answered | Cost |
|---|---|---|
| Did it follow the rules? | Code: 5 picks, none already read, no repeated author, each pick seen in the catalog, each reason names a book from my log | free |
| Did it explore? | Code: catalog searches that aren't just looking up a title it already had in mind | free |
| Are the reasons backed by evidence? | Ragas faithfulness: a small judge model checks every claim against my log and the catalog entry | cents |
| Does it match what I read next? | Code: title, author and genre overlap with hidden books. Reported, not used to choose a prompt (see below) | free |

`evals/run_recs_eval.py` hides 10 books at a time, in 4 different windows of my history, and
runs every prompt on the same windows, so prompts are compared pair by pair. The agent runs
are the expensive part, so each one is saved, and scoring it again is free. A spending
limit is required. `evals/judge_reasons.py` then grades the saved reasons.

### Results: prompt v3 against v4

2026-12-23, Sonnet 5.6, 4 windows, 1 run per prompt and window, so 20 picks per prompt.
Agent runs cost $0.73 and the judge $0.09.

| Check | v3 | v4 | Windows where v4 was higher / lower / same |
|---|---|---|---|
| Faithfulness: share of claims backed by my log or the catalog | 0.47 | **0.79** | 4 / 0 / 0 |
| Reasons with every claim backed | 1 of 20 | **11 of 20** | 4 / 0 / 0 |
| Open searches per run | 1 | **9** | 4 / 0 / 0 |
| Reasons that name a book from my log | **18 of 20** | 16 of 20 | 1 / 3 / 0 |
| Reasons within 30 words | **20 of 20** | 19 of 20 | 0 / 1 / 3 |
| 5 picks delivered, all in the catalog, none already read, no repeated author | all | all | same |
| Title and author hits | 0 | 0 | same |
| Genre overlap (reported only) | 0.25 | 0.24 | 1 / 3 / 0 |
| Cost and tool calls per run | **$0.078**, 21.8 | $0.104, 29.5 | |

**Decision: v4 is live.** Its reasons are better backed and it explores the catalog instead of
confirming books it already had in mind. That costs 33% more per run, about 8 cents more a
month at 3 books a month.

**It broke my own rule, and I'm overriding it.** Before the run I wrote that v4 goes live only
if no rule check gets worse. Two did: two fewer reasons name a book from my log, and one is
over 30 words. ("In catalog" couldn't improve either: both were already perfect.) With 20 picks, one reason can flip a check, so "no worse at all" was too
strict. The next rule should say how much worse is acceptable.

**I checked whether v4 was gaming the score.** A reason that only repeats the catalog blurb is
fully backed but says nothing about me. The four v4 reasons that don't name a log book all
scored 1.0, so some of the gain could come from that. Leaving those four out, v4 still scores
0.73 against 0.47, and 7 of its reasons are fully backed and name one of my books, against
none for v3.

**What this does not show:**

- **That v4 picks better books.** No check here measures taste. My 👍/👎 on each pick is the
  measure for that.
- **That v3 was making things up.** The judge marks a claim as unsupported when it isn't in the
  log or the catalog entry, even if it is true. v3's reason for The Remains of the Day scored
  0.00, but the book really is about a butler looking back on a life of service. Claude knew
  that from memory.
- **A precise size for the gain.** It is one run per window, graded by one small judge model.
  The direction was the same in all 4 windows, which is why I trust it.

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

The rule I set before the run: v4 goes live only if those improve and no rule check gets worse.
The results above say what happened.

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
  injection rules. This backtest was not rerun on them; the newer eval above was.

**Next:** the eval above replaces this one. About 60k input tokens per run is mostly the tool loop
re-sending context, so prompt caching is the next cost experiment.

**Running cost:** I finished 36 books in 2026, about 3 a month. At one run per book, prompt v4
with caching ($0.104) is roughly $0.30 a month. This backtest's $0.149 was about $0.50.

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
