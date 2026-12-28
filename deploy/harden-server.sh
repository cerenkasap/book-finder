#!/usr/bin/env bash
# Server hardening for the Oracle VM. Safe to re-run. Run on the VM:
#   ~/book-finder/deploy/harden-server.sh
#
# 1. Security updates install themselves every night (unattended-upgrades).
# 2. fail2ban blocks an address for an hour after 5 failed SSH logins in 10 minutes.
# 3. SSH accepts keys only: no passwords, no root login.
set -euo pipefail

echo "==> Automatic security updates"
sudo apt-get update -y
sudo apt-get install -y unattended-upgrades fail2ban
# Security updates only, every day. A kernel update waits for a reboot you choose:
# Automatic-Reboot stays off so the site never goes down on its own at night.
sudo tee /etc/apt/apt.conf.d/20auto-upgrades >/dev/null <<'CONF'
APT::Periodic::Update-Package-Lists "1";
APT::Periodic::Unattended-Upgrade "1";
APT::Periodic::AutocleanInterval "7";
CONF
sudo systemctl enable --now unattended-upgrades

echo "==> fail2ban for SSH"
sudo tee /etc/fail2ban/jail.d/sshd.local >/dev/null <<'CONF'
[sshd]
enabled  = true
backend  = systemd
maxretry = 5
findtime = 10m
bantime  = 1h
CONF
sudo systemctl enable fail2ban
sudo systemctl restart fail2ban

echo "==> SSH: keys only"
# Checked first, so this can never lock you out: it stops if your user has no key.
if [ ! -s "$HOME/.ssh/authorized_keys" ]; then
  echo "No SSH key in ~/.ssh/authorized_keys; leaving SSH settings alone." >&2
else
  sudo tee /etc/ssh/sshd_config.d/10-bookfinder.conf >/dev/null <<'CONF'
PasswordAuthentication no
KbdInteractiveAuthentication no
PermitRootLogin no
CONF
  sudo sshd -t # refuse to reload a broken config
  sudo systemctl reload ssh
fi

echo
sudo fail2ban-client status sshd | sed -n '1,6p'
echo "Done. Pending security updates install tonight; check with: sudo unattended-upgrade --dry-run"
