# Book Finder

Vibe search for books ("quiet, short, about attention") with an eval harness and LLMOps basics.
Status: **v1 baseline** (inverted-index search, API, Docker, CI, eval gate).

## Idea in one picture

```
User -> FastAPI /search -> SearchIndex -> ranked books
                              ^
        evals/run_eval.py measures it (recall@k) and gates CI
```

Roadmap (one layer at a time, each measured by the eval set):

| Version | Adds |
|---|---|
| v1 | API, Docker, CI, ruff + ty + pytest, eval gate, baseline numbers |
| v1.5 | Open Library data (data dumps + Polars), Postgres + pgvector, hybrid search, reranking |
| v2 | Chat agent (tools, memory, retries, guardrails), tracing, taste profile, Redis cache, AWS deploy |
| v3 | MCP server (NYT Books API tools), system design write-up, load test |

## Run it

```bash
uv sync
uv run uvicorn bookfinder.main:app --reload
curl "localhost:8000/search?q=quiet+short+novella"
docker compose up --build
```

## Reading log

Your private page is at **/me** (it asks for the app password, `BOOKFINDER_API_KEY`).
The main address sends visitors straight to the public shelf, so they never see a password.

Log books you finish; step 2 turns this history into recommendations.

- Open `http://localhost:8000/` for a small form (works on a phone), or call the API:

```bash
curl -X POST localhost:8000/finished -H 'Content-Type: application/json' \
  -d '{"title": "Stoner", "author": "John Williams", "rating": 5}'
curl localhost:8000/finished
```

- **Sync from [Hardcover](https://hardcover.app):** mark a book Read in the Hardcover app and
  it lands here. Create a token in Hardcover (Settings > Hardcover API) with only the
  `read:me:content`, `read:library` and `read:catalog:data` scopes, then set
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
It never shows private notes, and ratings are off by default (`BOOKFINDER_PUBLIC_RATINGS`).

### Credits

The public shelf is inspired by [Shelf Portrait](https://www.shelfportrait.app/), built by
Carol: the spine shelf, hover cards, typed greeting and "What should I read next?" idea all
come from there. Thank you, Carol! This is an independent implementation with its own code
and styling.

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

## Deploy (Oracle Cloud Always Free)

On a fresh Ubuntu 24.04 VM (Ampere A1, 2 OCPU / 12 GB), after allowing TCP 80 and 443
in the VCN security list:

```bash
curl -fsSL https://raw.githubusercontent.com/cerenkasap/book-finder/main/deploy/setup-server.sh | bash
# log out and back in, add your Hardcover token to ~/book-finder/.env, then:
~/book-finder/deploy/deploy.sh
```

This runs the API, Postgres and Caddy (automatic HTTPS on `<ip>.sslip.io`), with a
nightly `pg_dump` backup. Monitoring runs elsewhere on purpose: see `monitoring/`.

## Quality gate (same as CI)

```bash
uv run ruff check . && uv run ruff format --check .
uv run ty check src
uv run pytest   # Postgres tests run when BOOKFINDER_TEST_DATABASE_URL is set
uv run python evals/run_eval.py --k 5 --min-recall 0.6
```

## Baseline results

Fill in after each change (this table is your interview story):

| Version | recall@5 | p50 latency | notes |
|---|---|---|---|
| v1 baseline | see eval output | | token overlap |

See `docs/LLMOPS.md` for the LLMOps plan and `docs/DECISIONS.md` for design choices.
