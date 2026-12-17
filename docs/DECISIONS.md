# Design decisions

Write one short entry per decision: what, why, what breaks at scale.

- **Monolith first.** One service in v1. Split out ingest and agent only when
  there is a reason (different scaling or release cadence).
- **Inverted index (dict of sets).** O(1) id lookup, query cost depends on matches, not catalog size.
- **Eval gate in CI.** Search quality is a tested behavior, not a vibe.
- **Prices from config, never hardcoded.** They change.
- **Postgres + pgvector, hosted on Neon.** A reading log is a small table (book, date,
  rating), so relational fits. pgvector keeps recommendations in the same database
  instead of adding a vector store. Neon over Supabase: plain Postgres with nothing
  unused bundled, and free projects scale to zero instead of being paused after a week
  idle. MongoDB Atlas would also work; Postgres is the more common skill.
- **Reading log behind a small interface.** `PostgresReadingLog` in production,
  `InMemoryReadingLog` in tests and when no DB URL is set, so the app runs with zero setup.
- **Dedupe on (lower(title), lower(author), finished_on).** A unique index makes CSV
  re-imports safe (`ON CONFLICT DO NOTHING`). Re-reading a book on another day is a new row.
- **CSV import, not API sync.** Goodreads closed its API and StoryGraph has none; both
  export CSV. Format is detected from the header row.
- **Schema as an idempotent SQL file run at startup.** Enough for one table. Move to
  Alembic when the schema needs real migrations (renames, backfills).
- **One connection per request.** Fine for a personal app. At scale: a connection pool
  (psycopg_pool) and Neon's pooled endpoint.
- **Shared API key for writes.** One user, so a single secret in `X-API-Key` is enough;
  `hmac.compare_digest` avoids timing leaks. Multi-user would need real auth.
