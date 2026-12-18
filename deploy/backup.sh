#!/usr/bin/env bash
# Nightly Postgres dump, gzipped, 14 days kept. Restore with:
#   gunzip -c FILE.sql.gz | docker compose exec -T db psql -U bookfinder bookfinder
# These live on the VM; copy one off now and then (scp) in case the VM is lost.
set -euo pipefail
cd "$(dirname "$0")/.."
dest="$HOME/backups"
mkdir -p "$dest"
file="$dest/bookfinder-$(date +%F).sql.gz"
docker compose exec -T db pg_dump -U bookfinder --clean --if-exists bookfinder | gzip > "$file.tmp"
mv "$file.tmp" "$file"
find "$dest" -name 'bookfinder-*.sql.gz' -mtime +14 -delete
echo "$(date -Is) backup ok: $file ($(du -h "$file" | cut -f1))"
