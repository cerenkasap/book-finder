# Setup and usage

How to run, use and deploy Book Finder. For what it is and why, start with the
[README](../README.md).

## Run locally

```bash
uv sync
uv run uvicorn bookfinder.main:app --reload
# or, with Postgres:
docker compose up --build
```

Settings are environment variables; [`.env.example`](../.env.example) lists them all.

## Reading log

Your private page is at **/me** (it asks for the app password, `BOOKFINDER_API_KEY`).
The main address sends visitors straight to the public shelf, so they never see a password.

Log books you finish; the recommender agent reads this history.

- Open `http://localhost:8000/me` for a small form (works on a phone), or call the API:

```bash
curl -X POST localhost:8000/finished -H 'Content-Type: application/json' \
  -d '{"title": "Stoner", "author": "John Williams", "rating": 5}'
curl localhost:8000/finished
```

- **Sync from [Hardcover](https://hardcover.app):** mark a book Read in the Hardcover app and
  it lands here. Create a token in Hardcover (Settings > Hardcover API) with only the
  `read:me:content`, `read:library`, `read:catalog:data` and `read:catalog:search` scopes (search: the recommender and friends' book details), then set
  `BOOKFINDER_HARDCOVER_TOKEN`. Sync with the form's "Sync now" button or
  `curl -X POST localhost:8000/sync/hardcover`, or set `BOOKFINDER_HARDCOVER_SYNC_MINUTES`
  to sync on a timer. The first run pulls your whole history (Goodreads imports included);
  later runs fetch only what changed.
- Storage: set `BOOKFINDER_DATABASE_URL` (local Docker Postgres or Neon, see `.env.example`).
  Without it the log lives in memory. `docker compose up` starts Postgres for you.
- Once deployed, set `BOOKFINDER_API_KEY`; writes then need an `X-API-Key` header
  (the form stores it in your browser).

## Public shelf

`/shelf` is a read-only page you can share. Your finished books stand as spines, in the main
colour of each cover, on one long shelf (newest first, with a bookend per year). Hover or focus a spine for a card with the
title, author, when you finished it and its genres; click it for the cover and blurb.
Visitors can search in plain words ("short sad novels"), filter by genre, and add a
recommendation under "What should I read next?" (hidden until you approve it; you get an
ntfy push). Approved recommendations get their own shelf.
It never shows private notes. Ratings are off by default (`BOOKFINDER_PUBLIC_RATINGS`), but the
reason Claude gives for a pick can still mention one ("you gave X five stars").

## Ask Claude about your library (MCP server)

`bookfinder-mcp` turns your reading log into tools that Claude can call, so you can ask
things like *"What did I read in 2025?"*, *"Have I read anything by Ishiguro?"* or
*"I just finished Dune, log it with 4 stars"*. It runs on your computer and talks to your
deployed book-finder with your API key, so it always sees live data.

| Tool | What it does |
| --- | --- |
| `reading_history` | Finished books, newest first, by year or genre |
| `reading_stats` | Books per year, favourite genres and authors, average rating |
| `search_my_books` | Check whether you've read something (title, author, genre, notes) |
| `log_finished_book` | Add a book you just finished |
| `visitor_recommendations` | Books visitors recommended on your public shelf |
| `review_recommendation` | Approve one (it shows on the shelf) or dismiss it |

Read-only tools are marked as such, so clients can run them without asking each time.

**Claude Desktop:** Settings → Developer → Edit Config, then add (use your own path, URL and key):

```json
{
  "mcpServers": {
    "book-finder": {
      "command": "uv",
      "args": ["--directory", "/Users/you/book-finder", "run", "bookfinder-mcp"],
      "env": {
        "BOOKFINDER_MCP_URL": "https://<your-ip>.sslip.io",
        "BOOKFINDER_API_KEY": "<the key from the server's .env>"
      }
    }
  }
}
```

Restart Claude Desktop and the tools appear under the 🔨 icon.
**Claude Code:** `claude mcp add book-finder -e BOOKFINDER_MCP_URL=... -e BOOKFINDER_API_KEY=... -- uv --directory /path/to/book-finder run bookfinder-mcp`

## Recommender agent

After you log a new book (at most once a day; or from the ⋯ menu, "Get new picks from Claude") an agent reads your log and
puts 5 books on the shelf under *Picked for me by Claude*, each with a one-line reason you
see on hover. Your phone gets an ntfy push with the list.

The agent runs in its own container, `recommender`, and takes its work from a job queue. See
it with `docker compose logs recommender`. If a run fails it is tried up to three times, then you get a push
and the reason shows on /me. To look at the queue yourself:
`SELECT id, status, attempts, run_at, error FROM jobs ORDER BY id DESC LIMIT 10;`

**See a run step by step.** Each run is one trace in Jaeger: the request that asked for it, every
Claude request and tool call, the delivery and the phone push. Jaeger has no login, so on the
server it isn't open to the internet. Reach it through SSH from your own computer:

```bash
ssh -N -L 16686:localhost:16686 ubuntu@<server ip>   # leave it open
```

Then open http://localhost:16686, choose the service `recommender` and select **Find Traces**.
Jaeger keeps the last 1,000 traces in memory, so they are gone after it restarts. Page views aren't
traced. Without Docker, tracing is off unless `BOOKFINDER_OTLP_ENDPOINT` is set.

How it works: Claude Sonnet 5.6 runs a tool loop (Anthropic SDK tool runner) over the same
library tools as the MCP server, plus a Hardcover catalog search:

1. `reading_stats` and `reading_history` to see what you read, rate highly and note.
2. It forms 2–3 taste hypotheses, then `search_catalog` for candidates.
3. `search_my_books` and `friends_suggestions` to skip what you've read and what friends
   already recommended (those have their own shelf; the code removes any that slip through).
4. It returns typed JSON (`Picks`); code then drops anything already in your log, so a
   repeat can never reach the shelf even if the model slips.

Under the picks, **How Claude picked these** opens the latest run: every tool call with
what it searched and found, the books the code check removed, and the model, tokens,
seconds and cost (set `BOOKFINDER_RECOMMENDER_PRICE_IN`, `_OUT`, `_CACHE_READ` and
`_CACHE_WRITE` to show cost; without the cache prices, cached runs show no cost). It lists
counts and titles only, never your private notes.

The prompt lives in `prompts/recommender_v4.txt` (other versions are kept for comparison; `BOOKFINDER_RECOMMENDER_PROMPT` picks one). To turn it on, set `ANTHROPIC_API_KEY` in
`.env` (on your own computer you can use `ant auth login` instead, ant CLI:
https://platform.claude.com/docs/en/cli-sdks-libraries/cli/quickstart). The model is one
setting, `BOOKFINDER_RECOMMENDER_MODEL`; the [backtest](EVALS.md) compares models on your own
history. (Opus 5.6 needs your Claude Console organization to use 30-day data retention.)

## Deploy (Oracle Cloud Always Free)

On a fresh Ubuntu 24.04 VM (Ampere A1, 2 OCPU / 12 GB), after allowing TCP 80 and 443
in the VCN security list:

```bash
curl -fsSL https://raw.githubusercontent.com/cerenkasap/book-finder/main/deploy/setup-server.sh | bash
# log out and back in, add your Hardcover token to ~/book-finder/.env, then:
~/book-finder/deploy/deploy.sh
```

This runs the web app, the recommender, the notifier, Jaeger, Postgres and Caddy (automatic HTTPS on
`<ip>.sslip.io`). The script creates the secrets the services use between themselves
(`BOOKFINDER_SERVICE_KEY`, `BOOKFINDER_JOBS_DB_PASSWORD`) and keeps them in `.env`. There is a
nightly `pg_dump` backup. Setup also runs `deploy/harden-server.sh` (nightly security updates,
fail2ban for SSH, key-only SSH); on a server set up before it existed, run it once by hand. Monitoring runs elsewhere on purpose: see [`monitoring/`](../monitoring/README.md).

## Compare recommender prompts (costs money)

On the VM, where the keys already are. It runs in a throwaway container, so the live app isn't
touched. It needs `BOOKFINDER_RECOMMENDER_PRICE_IN`, `_OUT`, `_CACHE_READ` and
`_CACHE_WRITE` in `.env`. The two judge
prices are dollars per million tokens for the judge model (Claude Haiku 5.5 by default).

```bash
cd ~/book-finder
JUDGE_PRICE_IN=0.10 JUDGE_PRICE_OUT=0.50 nohup ./deploy/run-evals.sh \
  --prompts recommender_v3 recommender_v4 --max-cost 1.30 > ~/eval.log 2>&1 &
tail -f ~/eval.log   # Ctrl+C stops watching, not the eval
```

`nohup` keeps it going if the SSH connection drops. If it did stop halfway, run the same
command with `RESUME=latest` in front: finished runs are kept and not paid for again.

`--max-cost` covers the agent runs; the judge adds a few cents. Runs are saved in
`evals/runs/`, which Git ignores because they hold private notes. What the checks mean is in
[EVALS.md](EVALS.md).
