# Profiling: where the time and money go

Measured 2026-12-23, before the fixes below. No paid model calls and no load on the live
site: the pages ran on a local copy with my 172 books, and the agent numbers come from
replaying the last live run (2026-12-22, Sonnet 5.6) through the real agent loop.

**In one line:** the pages are fast enough, and the money goes on Claude re-reading the same
text. Each request in the agent's loop reads the whole conversation so far again.

**Status:** fixes 1, 3 and 4 are in the code (3 is measured in [RELIABILITY.md](RELIABILITY.md)). Their real saving isn't measured yet: that needs a
paid run, or the next automatic one.

## The recommender: $0.111 and 15 seconds a run

The run made 19 tool calls, read 45,588 tokens and wrote 2,024. **82% of the cost is reading.**

| Request | Reads | New text | Cost now | With caching |
|---|---|---|---|---|
| 1. Start | 1,906 | 1,906 | $0.006 | $0.007 |
| 2. After reading my history | 10,685 | 8,778 | $0.027 | $0.028 |
| 3. After 8 catalog searches | 16,261 | 5,576 | $0.037 | $0.020 |
| 4. After checking 7 titles, writes the picks | 16,737 | 476 | $0.041 | $0.011 |
| **Total** | **45,588** | **16,737** | **$0.111** | **$0.065** |

What it reads, counted each time it is read: my reading history 54%, catalog results 22%,
prompt and tool definitions 16%, everything else 8%.

**Prompt caching would save about 42% a run**, because about 29,000 of the 45,588 tokens are
repeats. A repeat costs $0.10 per million tokens instead of $2, and storing new text costs
$2.50 instead of $2 ([prices](https://platform.claude.com/docs/en/build-with-claude/prompt-caching),
checked 2026-12-23).

**What is real and what is estimated.** The totals, tool calls and seconds are from the live
run. The split between requests is an estimate: the saved trace doesn't say which calls were
sent together, the catalog text is a stand-in of similar length, and my private notes are
missing. Regrouping the first calls (4 to 7 requests) moves the caching saving between 42% and
52% and the history share between 52% and 57%, so the ranking holds either way.

**Time.** The 8 catalog searches run one after another, and each opens a new secure connection
to Hardcover. From the test machine a new connection took about 380 ms per call and a reused
one about 80 ms, so reuse could save roughly 2 of the 15 seconds. This used a trivial request,
not a real search. The run is in the background, so nobody waits for it.

## The pages: about 30 ms

| | Median | Slowest 5% |
|---|---|---|
| `/api/shelf`, the shelf's data | 31 ms | 38 ms |
| `/shelf`, the page | 12 ms | 14 ms |
| `/finished`, all books | 13 ms | 16 ms |
| `/me`, `/search` | under 2 ms | under 2 ms |
| `/api/shelf`, 20 visitors at once | 267 ms | 430 ms |

**Opening database connections is most of it.** `/api/shelf` opens 3 connections at about 6 ms
each. Built with one reused connection, the same data takes 4 ms instead of 28 ms. The queries
are not the problem: Postgres reads and sorts all 172 books in 0.3 ms.

**The book blurbs are most of the download.** The shelf's data is 193 KB (67 KB compressed).
Without blurbs it would be 55 KB (10 KB compressed), but search uses the blurbs too.

## Hardcover sync: fine

A routine sync is 2 requests to Hardcover, about half a second if each takes 250 ms. A full
re-read of all 172 books takes 2.4 s and opens 174 database connections; with one it is 0.8 s.

## Fixes, biggest first

| # | Fix | Expected effect | Size and risk |
|---|---|---|---|
| 1 | Prompt caching | about 42% off each run, $0.111 to about $0.065 | Small. Cached tokens must be counted too, or the cost shown on the shelf would be wrong |
| 2 | Send reading history as short lines, not JSON | history text about 45% smaller | Small, but it changes what Claude reads, so rerun the eval |
| 3 | Connection pool for Postgres | `/api/shelf` from about 30 ms to under 10 ms | Small |
| 4 | Save each request's tokens and time in the trace | none; replaces the estimates above with real numbers | Small. Best done with 1 |
| 5 | Reuse the Hardcover connection | about 2 s off a 15 s run | Small |

Not worth doing now: changing the queries, adding an index, or loading blurbs separately.

**In proportion:** at about 3 runs a month, caching saves around 15 cents a month. It matters
more for evals, where runs add up.

## Run it again

```bash
uv run python profiling/profile_agent.py --price-in 2 --price-out 10 \
    --price-cache-write 2.5 --price-cache-read 0.1        # --split 1..3 tests the grouping guess
uv run python profiling/profile_app.py --database-url postgresql://.../an_empty_scratch_db
```

Measured on a 4-core cloud machine, Python 3.13, Postgres 16 on the same machine. The live
server is a 2-core ARM machine, so its times will differ; the proportions should be similar.
