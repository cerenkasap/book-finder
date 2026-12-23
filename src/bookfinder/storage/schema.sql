-- Reading log. Runs at startup; every statement is idempotent.
-- Step 2 adds: CREATE EXTENSION vector + an embedding column for recommendations.

CREATE TABLE IF NOT EXISTS finished_books (
    id           BIGSERIAL PRIMARY KEY,
    title        TEXT NOT NULL,
    author       TEXT NOT NULL,
    finished_on  DATE NOT NULL DEFAULT CURRENT_DATE,
    rating       SMALLINT CHECK (rating BETWEEN 1 AND 5),
    notes        TEXT,
    isbn         TEXT,
    source       TEXT NOT NULL DEFAULT 'api',
    hardcover_id BIGINT UNIQUE,  -- Hardcover user_book id; NULL for form/API entries
    description  TEXT,
    created_at   TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- Same book finished on the same day is one row, so a re-sync never duplicates.
CREATE UNIQUE INDEX IF NOT EXISTS finished_books_dedupe
    ON finished_books (lower(title), lower(author), finished_on);

CREATE INDEX IF NOT EXISTS finished_books_finished_on ON finished_books (finished_on DESC);

-- Incremental sync: remember the newest updated_at seen per source.
-- Added after v1: cover image from Hardcover.
ALTER TABLE finished_books ADD COLUMN IF NOT EXISTS cover_url TEXT;
-- Added for the public shelf: up to 3 genres from Hardcover's tags.
ALTER TABLE finished_books ADD COLUMN IF NOT EXISTS genres TEXT[] NOT NULL DEFAULT '{}';
-- Main cover colour (#rrggbb) for the public shelf's spines; '' = no usable cover.
ALTER TABLE finished_books ADD COLUMN IF NOT EXISTS spine_color TEXT;

CREATE TABLE IF NOT EXISTS sync_state (
    source TEXT PRIMARY KEY,
    cursor TIMESTAMPTZ NOT NULL
);

-- Book suggestions from visitors of the public shelf. Hidden until approved.
CREATE TABLE IF NOT EXISTS suggestions (
    id           BIGSERIAL PRIMARY KEY,
    title        TEXT NOT NULL,
    author       TEXT,
    suggested_by TEXT,
    message      TEXT,
    status       TEXT NOT NULL DEFAULT 'pending'
                 CHECK (status IN ('pending', 'approved', 'dismissed')),
    created_at   TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS suggestions_status ON suggestions (status, created_at DESC);
-- Details looked up in the Hardcover catalog, so friends' picks get a blurb and a real colour.
ALTER TABLE suggestions ADD COLUMN IF NOT EXISTS description TEXT;
ALTER TABLE suggestions ADD COLUMN IF NOT EXISTS genres TEXT[] NOT NULL DEFAULT '{}';
ALTER TABLE suggestions ADD COLUMN IF NOT EXISTS isbn TEXT;
ALTER TABLE suggestions ADD COLUMN IF NOT EXISTS spine_color TEXT;
ALTER TABLE suggestions ADD COLUMN IF NOT EXISTS details_checked BOOLEAN NOT NULL DEFAULT false;

-- The recommender agent's latest picks (replaced on every run).
CREATE TABLE IF NOT EXISTS picks (
    id           BIGSERIAL PRIMARY KEY,
    run_at       TIMESTAMPTZ NOT NULL,
    position     INT NOT NULL,
    title        TEXT NOT NULL,
    author       TEXT NOT NULL,
    reason       TEXT NOT NULL,
    suggested_by TEXT
);

-- How the latest picks were made (tool steps, tokens, time), shown on the shelf.
CREATE TABLE IF NOT EXISTS pick_runs (
    run_at timestamptz PRIMARY KEY,
    result jsonb NOT NULL
);

-- My 👍/👎 on picks. Kept apart from `picks`, which each run replaces.
CREATE TABLE IF NOT EXISTS pick_feedback (
    run_at   TIMESTAMPTZ NOT NULL,
    title    TEXT NOT NULL,
    author   TEXT NOT NULL,
    model    TEXT,
    vote     SMALLINT NOT NULL CHECK (vote IN (-1, 1)),
    voted_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (run_at, title)
);

-- The job queue (storage/job_queue.py): one row per piece of slow work.
CREATE TABLE IF NOT EXISTS jobs (
    id          BIGSERIAL PRIMARY KEY,
    kind        TEXT NOT NULL,
    payload     JSONB NOT NULL DEFAULT '{}',
    dedupe_key  TEXT,
    status      TEXT NOT NULL DEFAULT 'waiting'
                CHECK (status IN ('waiting', 'running', 'done', 'failed')),
    run_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    attempts    INT NOT NULL DEFAULT 0,
    claim       UUID,         -- who holds it: a new token for every claim
    lease_until TIMESTAMPTZ,  -- the claim runs out then, unless the worker renews it
    result      JSONB,        -- saved before delivery, so a retry doesn't pay twice
    error       TEXT,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    finished_at TIMESTAMPTZ
);
-- At most one waiting job per key: three books in a week share one run.
CREATE UNIQUE INDEX IF NOT EXISTS jobs_one_waiting ON jobs (dedupe_key) WHERE status = 'waiting';
CREATE INDEX IF NOT EXISTS jobs_open ON jobs (kind, run_at) WHERE status IN ('waiting', 'running');
-- The trace this job belongs to (tracing.py), so the worker's steps join the request's.
ALTER TABLE jobs ADD COLUMN IF NOT EXISTS trace TEXT;
-- Which job made the current picks, so delivering the same job twice changes nothing.
ALTER TABLE pick_runs ADD COLUMN IF NOT EXISTS job_id BIGINT;
