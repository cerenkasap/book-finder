#!/usr/bin/env bash
# One-time setup for a fresh Ubuntu 24.04 VM (Oracle Cloud Always Free, Ampere A1).
# Run on the VM as the default `ubuntu` user:
#   curl -fsSL https://raw.githubusercontent.com/cerenkasap/book-finder/main/deploy/setup-server.sh | bash
# Safe to re-run.
set -euo pipefail

REPO_URL="${REPO_URL:-https://github.com/cerenkasap/book-finder.git}"
BRANCH="${BRANCH:-main}"
APP_DIR="${APP_DIR:-$HOME/book-finder}"

echo "==> Installing Docker and git"
sudo apt-get update -y
sudo apt-get install -y docker.io docker-compose-v2 git cron
sudo systemctl enable --now docker
sudo usermod -aG docker "$USER"

echo "==> Opening ports 80 and 443 in the VM firewall"
# Oracle's Ubuntu images ship iptables rules that reject everything except SSH.
# Insert ACCEPT rules before that REJECT. (The VCN security list must allow them too.)
for port in 80 443; do
  if ! sudo iptables -C INPUT -p tcp --dport "$port" -j ACCEPT 2>/dev/null; then
    sudo iptables -I INPUT 5 -p tcp --dport "$port" -m state --state NEW -j ACCEPT
  fi
done
sudo apt-get install -y iptables-persistent
sudo netfilter-persistent save

echo "==> Fetching the app"
if [ -d "$APP_DIR/.git" ]; then
  git -C "$APP_DIR" fetch origin "$BRANCH"
  git -C "$APP_DIR" checkout "$BRANCH"
  git -C "$APP_DIR" pull --ff-only origin "$BRANCH"
else
  git clone --branch "$BRANCH" "$REPO_URL" "$APP_DIR"
fi
cd "$APP_DIR"

if [ ! -f .env ]; then
  ip="$(curl -fsS https://ifconfig.me || true)"
  key="$(python3 -c 'import secrets; print(secrets.token_urlsafe(32))')"
  cat > .env <<ENV
BOOKFINDER_DOMAIN=${ip:-YOUR.IP.HERE}.sslip.io
BOOKFINDER_API_KEY=$key
BOOKFINDER_HARDCOVER_TOKEN=
BOOKFINDER_HARDCOVER_SYNC_MINUTES=30
# Uptime Kuma push URL for the sync heartbeat (optional)
BOOKFINDER_HEARTBEAT_URL=
ENV
  chmod 600 .env
  echo "==> Created .env. Add your Hardcover token: nano $APP_DIR/.env"
fi

echo "==> Installing the nightly backup (03:15, keeps 14 days)"
chmod +x deploy/backup.sh
( crontab -l 2>/dev/null | grep -v 'deploy/backup.sh' ; \
  echo "15 3 * * * $APP_DIR/deploy/backup.sh >> $HOME/backups/backup.log 2>&1" ) | crontab -
mkdir -p "$HOME/backups"

echo "==> Hardening: security updates, fail2ban, SSH keys only"
"$APP_DIR/deploy/harden-server.sh"

echo
echo "Done. Next:"
echo "  1. Log out and back in (so the docker group applies)."
echo "  2. nano $APP_DIR/.env   (paste BOOKFINDER_HARDCOVER_TOKEN)"
echo "  3. cd $APP_DIR && deploy/deploy.sh"
