# Design decisions

Write one short entry per decision: what, why, what breaks at scale.

- **Monolith first.** One service in v1. Split out ingest and agent only when
  there is a reason (different scaling or release cadence).
- **Inverted index (dict of sets).** O(1) id lookup, query cost depends on matches, not catalog size.
- **Eval gate in CI.** Search quality is a tested behavior, not a vibe.
- **Prices from config, never hardcoded.** They change.
