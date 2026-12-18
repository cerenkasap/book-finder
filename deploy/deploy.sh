#!/usr/bin/env bash
# Pull the latest code and restart. Run on the VM from anywhere.
set -euo pipefail
cd "$(dirname "$0")/.."
git pull --ff-only
docker compose -f docker-compose.yml -f docker-compose.prod.yml up -d --build
docker compose -f docker-compose.yml -f docker-compose.prod.yml ps
domain="$(grep -E '^BOOKFINDER_DOMAIN=' .env | cut -d= -f2)"
echo "Live at https://$domain (first HTTPS certificate can take a minute)"
