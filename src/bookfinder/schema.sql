-- Reading log. Runs at startup; every statement is idempotent.
-- v1.5 step 2 adds: CREATE EXTENSION vector + an embedding column for recommendations.

CREATE TABLE IF NOT EXISTS finished_books (
    id          BIGSERIAL PRIMARY KEY,
    title       TEXT NOT NULL,
    author      TEXT NOT NULL,
    finished_on DATE NOT NULL DEFAULT CURRENT_DATE,
    rating      SMALLINT CHECK (rating BETWEEN 1 AND 5),
    notes       TEXT,
    isbn        TEXT,
    source      TEXT NOT NULL DEFAULT 'api',
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- Same book finished on the same day is one row, so CSV re-imports are safe.
CREATE UNIQUE INDEX IF NOT EXISTS finished_books_dedupe
    ON finished_books (lower(title), lower(author), finished_on);

CREATE INDEX IF NOT EXISTS finished_books_finished_on ON finished_books (finished_on DESC);
