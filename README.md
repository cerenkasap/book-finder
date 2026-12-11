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

## Quality gate (same as CI)

```bash
uv run ruff check . && uv run ruff format --check .
uv run ty check src
uv run pytest
uv run python evals/run_eval.py --k 5 --min-recall 0.6
```

## Baseline results

Fill in after each change (this table is your interview story):

| Version | recall@5 | p50 latency | notes |
|---|---|---|---|
| v1 baseline | see eval output | | token overlap |

See `docs/LLMOPS.md` for the LLMOps plan and `docs/DECISIONS.md` for design choices.
