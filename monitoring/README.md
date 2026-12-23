# Monitoring: Uptime Kuma on Fly.io + ntfy

Why a different provider: if the Oracle VM goes down, a monitor on the same VM goes
down with it and can't tell you.

## Deploy Kuma

```bash
brew install flyctl && fly auth signup   # or: fly auth login
cd monitoring
fly launch --no-deploy --copy-config --name bookfinder-kuma-<random>
fly volumes create kuma_data --size 1 --region yyz
fly deploy
```

Open `https://bookfinder-kuma-<random>.fly.dev` and create the admin account immediately
(the first visitor becomes admin).

## Monitors to add

| Monitor | Type | Target | Interval |
|---|---|---|---|
| App up | HTTP(s) - Keyword | `https://<domain>/health`, keyword `ok` | 60 s |
| Recommender and notifier | HTTP(s) | `https://<domain>/health/jobs` | 5 min |
| Form page | HTTP(s) | `https://<domain>/` | 5 min |
| Hardcover sync | Push | copy its push URL into `BOOKFINDER_HEARTBEAT_URL` on the VM | heartbeat 3600 s |

The push monitor alerts when the app stops reporting successful syncs (expired
Hardcover key, crash), which a plain uptime check can't see.

## Alerts to your phone

Settings > Notifications > Setup Notification > type **ntfy**:
server `https://ntfy.sh`, topic = your `BOOKFINDER_NTFY_TOPIC` (or a separate
`...-alerts` topic), priority high. Tick "Default enabled" and "Apply on all existing monitors".
