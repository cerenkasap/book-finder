#!/usr/bin/env bash
# Compare recommender prompts on the VM, where the keys already are. Costs money.
#   ~/book-finder/deploy/run-evals.sh --prompts recommender_v3 recommender_v4 --max-cost 1.30
# If it was interrupted, add RESUME=latest in front (or a file in evals/runs/) with the same
# options: finished runs are kept, only the missing ones are paid for, then the judge runs.
# Start it with nohup so a dropped SSH connection can't stop it (see docs/SETUP.md).
# Runs in a throwaway container, so the live app isn't touched. Needs the prices in .env:
# BOOKFINDER_RECOMMENDER_PRICE_IN, _OUT, _CACHE_READ and _CACHE_WRITE for the agent.
set -euo pipefail
cd "$(dirname "$0")/.."
env_value() {
  local line
  line="$(grep -E "^$1=." .env | tail -1)" || { echo "Set $1 in .env first" >&2; return 1; }
  echo "${line#*=}" | sed -E "s/[[:space:]]+#.*$//; s/^[\"']//; s/[\"']$//"
}
: "${JUDGE_PRICE_IN:?set JUDGE_PRICE_IN, dollars per million input tokens for the judge}"
: "${JUDGE_PRICE_OUT:?set JUDGE_PRICE_OUT, dollars per million output tokens for the judge}"

export ANTHROPIC_API_KEY BOOKFINDER_API_KEY BOOKFINDER_HARDCOVER_TOKEN
ANTHROPIC_API_KEY="$(env_value ANTHROPIC_API_KEY)"
BOOKFINDER_API_KEY="$(env_value BOOKFINDER_API_KEY)"
BOOKFINDER_HARDCOVER_TOKEN="$(env_value BOOKFINDER_HARDCOVER_TOKEN)"
price_in="$(env_value BOOKFINDER_RECOMMENDER_PRICE_IN)"
price_out="$(env_value BOOKFINDER_RECOMMENDER_PRICE_OUT)"
price_read="$(env_value BOOKFINDER_RECOMMENDER_PRICE_CACHE_READ)"
price_write="$(env_value BOOKFINDER_RECOMMENDER_PRICE_CACHE_WRITE)"
domain="$(env_value BOOKFINDER_DOMAIN)"
image=ghcr.io/astral-sh/uv:python3.12-bookworm-slim
if [ -n "$(docker ps -q --filter "ancestor=$image")" ]; then
  echo "An eval is still running. Wait for it, so nothing is paid for twice." >&2
  exit 1
fi
mkdir -p evals/runs
case "${RESUME:-}" in
  "") out="evals/runs/$(date -u +%Y%m%d-%H%M%S).jsonl" ;;
  latest) out="$(ls -t evals/runs/*.jsonl 2>/dev/null | head -1 || true)" ;;
  *) out="$RESUME" ;;
esac
if [ -n "${RESUME:-}" ] && [ ! -f "$out" ]; then
  echo "No saved runs to resume at '$out'" >&2
  exit 1
fi

# PYTHONUNBUFFERED shows each run as it finishes, instead of nothing until the end.
# The code is mounted read-only; only evals/runs can be written. .env itself is hidden.
run() {
  docker run --rm -e ANTHROPIC_API_KEY -e BOOKFINDER_API_KEY -e BOOKFINDER_HARDCOVER_TOKEN \
    -e UV_PROJECT_ENVIRONMENT=/tmp/venv -e UV_LINK_MODE=copy -e PYTHONDONTWRITEBYTECODE=1 \
    -e PYTHONUNBUFFERED=1 \
    -v "$PWD:/app:ro" -v /dev/null:/app/.env:ro -v "$PWD/evals/runs:/app/evals/runs" \
    -v bookfinder_evals_uv:/root/.cache/uv -w /app \
    "$image" uv run --frozen "$@"
}
run python evals/run_recs_eval.py --api "https://$domain" --out "$out" \
  --price-in "$price_in" --price-out "$price_out" \
  --price-cache-read "$price_read" --price-cache-write "$price_write" "$@"
run --group evals python evals/judge_reasons.py "$out" \
  --price-in "$JUDGE_PRICE_IN" --price-out "$JUDGE_PRICE_OUT"
