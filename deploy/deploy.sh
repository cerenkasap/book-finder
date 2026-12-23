#!/usr/bin/env bash
# Pull the latest code and restart. Run on the VM from anywhere.
set -euo pipefail
cd "$(dirname "$0")/.."
if [ "${1:-}" != "--pulled" ]; then
  git pull --ff-only
  exec ./deploy/deploy.sh --pulled # start again, in case the pull changed this script
fi

# Secrets the services use between themselves. Made once and kept in .env.
[ -z "$(tail -c1 .env)" ] || echo >> .env
for name in BOOKFINDER_SERVICE_KEY BOOKFINDER_JOBS_DB_PASSWORD; do
  if ! grep -qE "^$name=." .env; then
    echo "$name=$(openssl rand -hex 24)" >> .env
    echo "Created $name in .env"
  fi
done

docker compose -f docker-compose.yml -f docker-compose.prod.yml up -d --build
# Caddy keeps the old Caddyfile after a pull. Restart it (about a second) only when it changed.
if ! docker compose -f docker-compose.yml -f docker-compose.prod.yml exec -T caddy cat /etc/caddy/Caddyfile | cmp -s - deploy/Caddyfile; then
  docker compose -f docker-compose.yml -f docker-compose.prod.yml restart caddy
fi
docker compose -f docker-compose.yml -f docker-compose.prod.yml ps
domain="$(grep -E '^BOOKFINDER_DOMAIN=' .env | cut -d= -f2)"
echo "Live at https://$domain (first HTTPS certificate can take a minute)"
