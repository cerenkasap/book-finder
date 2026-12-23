# Book Finder: notes for Claude Code

## Commands
- Install: `uv sync`
- Run: `uv run uvicorn bookfinder.main:app --reload`
- Check: `uv run ruff check . && uv run ruff format --check . && uv run ty check src && uv run pytest`
- Eval: `uv run python evals/run_eval.py --k 5 --min-recall 0.6`

## Conventions
- Python 3.12, type hints everywhere, ruff for lint and format, ty for types, pytest for tests.
- Prompts live in `prompts/` as versioned files. No inline prompt strings.
- Prices and keys come from env/config. Never hardcode.
- Prefer dict/set for lookups. Comment the Big-O when it matters.
- Any change to search or prompts must report eval numbers before and after.
- Small steps: one feature, one commit, tests included.

## Layout
- `src/bookfinder/`: app wiring (`main.py`), `services.py`, `jobs.py`, `shelf.py`, `routes/` (thin HTTP),
  `agent/` (recommender), `storage/` (Postgres stores), `integrations/` (Hardcover, covers, ntfy),
  search (`search.py`), metrics (`metrics.py`), config. See the Code map in the README.
- `evals/`: gold set and runner. `tests/`: pytest. `docs/`: decisions and LLMOps plan.

## Goal
Portfolio project for AI engineer roles. Explain every design choice simply.
