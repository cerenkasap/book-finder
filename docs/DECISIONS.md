# Design decisions

Write one short entry per decision: what, why, what breaks at scale.

- **Monolith first.** One service in v1. Split out ingest and agent only when
  there is a reason (different scaling or release cadence).
- **Inverted index (dict of sets).** O(1) id lookup, query cost depends on matches, not catalog size.
- **Eval gate in CI.** Search quality is a tested behavior, not a vibe.
- **Prices from config, never hardcoded.** They change.
- **Postgres + pgvector, hosted on Neon.** A reading log is a small table (book, date,
  rating), so relational fits. pgvector (not used yet) would keep embeddings in the same
  database instead of adding a vector store. Neon over Supabase: plain Postgres with nothing
  unused bundled, and free projects scale to zero instead of being paused after a week
  idle. MongoDB Atlas would also work; Postgres is the more common skill.
- **Reading log behind a small interface.** `PostgresReadingLog` in production,
  `InMemoryReadingLog` in tests and when no DB URL is set, so the app runs with zero setup.
- **Dedupe on (lower(title), lower(author), finished_on).** A unique index means the same
  book can't be logged twice (`ON CONFLICT DO NOTHING`). Re-reading on another day is a new row.
- **Hardcover API sync, not CSV.** Goodreads closed its API; StoryGraph, Fable and Margins
  have none. Hardcover has a public GraphQL API with scoped personal tokens and imports a
  Goodreads library, so one sync covers both history and new books.
- **Incremental sync with a cursor.** Store the newest `updated_at` seen; each run asks only
  for rows changed after it. Routine run = 2 requests, well inside the free plan's 60/min.
  The cursor moves only after every row is stored, so a failed run is retried next time.
- **Upsert on Hardcover's id.** A rating or date changed in the app updates the row. A book
  already logged by hand is adopted (linked) instead of duplicated.
- **Least-privilege token.** Read-only scopes only; a leaked token can't modify the account.
- **Schema as an idempotent SQL file run at startup.** Enough for one table. Move to
  Alembic when the schema needs real migrations (renames, backfills).
- **One connection per request.** Fine for a personal app. At scale: a connection pool
  (psycopg_pool) and Neon's pooled endpoint.
- **Shared API key for writes.** One user, so a single secret in `X-API-Key` is enough;
  `hmac.compare_digest` avoids timing leaks. Multi-user would need real auth.
- **Oracle Always Free VM for app + Postgres.** 2 ARM cores / 12 GB for $0; the same
  docker compose as local, plus a prod override. Caddy gives HTTPS; sslip.io gives a
  hostname without buying a domain. Risk: Oracle can reclaim idle free VMs, hence backups.
- **Monitoring on a different provider (Uptime Kuma on Fly.io).** A monitor on the same
  VM dies with it. Push heartbeat after each sync catches silent failures, not just downtime.
- **Nightly pg_dump, 14 days.** Cheap and restorable with one command. At scale: managed
  Postgres with point-in-time recovery, or dumps shipped to object storage.
- **Public shelf is a separate, read-only view.** Its own response model lists exactly
  what visitors see (no notes, no ids); ratings are opt-in. The private page stays locked.
- **Open Library covers on the public page.** Hardcover asks public sites using its
  user-uploaded images to run their own takedown process; Open Library covers by ISBN avoid that.
- **Spine colours from the real covers, worked out on the server.** Browsers can't read
  pixels from another site's image, so after each sync the server downloads each new cover
  once, takes its main colour from a 64x64 thumbnail (Pillow, skipping white borders) and
  stores it. Books without a cover fall back to a bookcloth tone picked from the title.
- **Visitor suggestions: honeypot + per-IP rate limit + approval.** Enough for a personal
  page without CAPTCHAs or accounts.
- **MCP server as a thin client over the HTTP API, over stdio.** It runs on your own
  computer and calls the deployed API with the same key as the website, so there is one
  source of truth and one auth path, and nothing new is exposed on the internet. A remote
  (streamable HTTP) MCP endpoint would need OAuth for Claude's connectors; worth it only if
  more people use it. Tools are small and typed (structured output), read-only ones are
  annotated, and writes only happen when asked. The same tools will back the recommender agent.
- **Recommender agent on the Messages API tool runner.** The tools are my
  own Python functions over the reading log, so the SDK's tool runner is the least code:
  no sandbox to pay for, and it reuses the MCP server's library code.
  Managed Agents would make sense if the agent needed files or long sessions. Sonnet 5.6 at
  medium effort, with server-side fallbacks on so a refusal still returns picks.
- **Sonnet 5.6 by default, not Opus.** Picks run after every new book, so freshness
  matters more than squeezing out the best possible list, and Sonnet costs half as much
  per token. The backtest eval (Sonnet vs Opus on my own history) decides whether Opus
  earns its price; the model is one env setting.
- **The model picks, code guarantees.** Structured output (`Picks`) gives typed results,
  and a set lookup removes anything already read (O(books + picks)). The run records how
  many it removed, which is an eval metric: a good prompt keeps it at 0.
- **Backtest eval instead of a hand-made gold set.** My own future reading is the label:
  hide the last N books and measure title and author hit rate. Small and noisy, so it's
  averaged over several runs and reported, not used as a CI gate (it costs money).
- **Show the agent's work on the public page.** Each tool call is recorded as a short step
  (what it asked, what came back) and saved with the picks, so anyone can open "How Claude
  picked these" and see the searches, the books the code check removed, tokens, time and
  cost. Observability you can demo, and it keeps the agent honest. Steps hold counts and
  titles only, never private notes.
- **Run only after a new book, not on a timer.** No new reading means nothing new to
  learn from, so a quiet month costs nothing.

- **Friends' suggestions look like real books.** A visitor types only a title (and maybe
  an author), so after approval the app searches the Hardcover catalog once and keeps the
  blurb, genres, ISBN and cover colour. It only accepts the same title and author: no
  blurb beats the wrong book's blurb. Misses are marked checked so they aren't searched
  again; failed searches are retried on the next sync.

- **The same book from two friends is one spine.** Suggestions are kept as separate rows
  (each friend's note stays in the review list), and the public shelf merges approved ones
  by normalized title, so "Piranesi" and "piranesi: a novel" become one spine credited to
  "Ada and Ben". Merging at display time means nothing is lost and no migration is needed.

- **Sonnet stays the recommender after the first backtest, on cost.** On my real history (3
  runs each) Sonnet cost $0.149 a run vs $0.284 for Opus and used fewer tool calls. The
  quality scores can't separate them: neither hit a title, and Sonnet's author hits were 2
  picks out of 15. With no evidence that Opus is better, the cheaper model wins. Next is a
  fairer score (genre overlap) and human feedback. Details in [EVALS.md](EVALS.md).

- **Claude's picks and friends' picks stay separate.** v1 of the prompt treated friends'
  suggestions as strong candidates, so Claude's row repeated books already on the friends'
  row (3 of 5 in one live run). v2 tells Claude to avoid them, and the code removes any that
  slip through, the same "model suggests, code checks" pattern as for books already read.
  Two rows now mean two independent sources, which is also easier to evaluate.

- **Defence in depth against prompt injection.** Visitors and catalog blurbs are untrusted
  text. Rather than trusting one layer, the agent gets less of it (titles only, no names
  or notes), the prompt calls it data, code drops unsafe picks, and the page renders text
  only. The prompt layer is the weakest, so the code check is what the tests lean on. A
  paid red-team eval measures how often the model is fooled, separately from whether the
  attack reaches the page.

- **Restructured by job, with no behaviour change.** `main.py` had grown to 590 lines of
  routes, background loops and page models. It is now split into thin route files, plain
  functions for the jobs, one module for what the public may see, and folders for the
  agent, storage and outside services. App state is one typed `Services` object instead
  of loose attributes, so the type checker covers it. The pages' CSS and JS moved out of
  the HTML. Every test passed before and after the move, with the search eval unchanged
  at 0.857, which is the point of having them.

- **New synced fields backfill themselves once.** Genres were added after most books had
  been synced, and the sync only fetches books that changed on Hardcover, so 0 of 172
  books on the live shelf had genres. Instead of a manual migration step, the sync keeps a
  small "fields version" marker: when the code starts storing a new field, the next sync
  re-reads the whole history once, then goes back to incremental. One extra page of
  requests, no deploy-day checklist.

- **My 👍/👎 is the online metric.** The backtest asks "did Claude predict the book I read
  next?", which is too strict: a great pick I haven't got to yet scores zero. So /me lets me
  rate each pick, and the liked rate is tracked overall and per model. Votes have their own
  table because each run replaces the picks, and a vote only counts for a current pick, so
  every vote ties to a real run and model. The public page shows counts only.

- **Prompt caching on the agent's loop.** Every request reads the whole conversation again,
  so most input is text Claude has just read. One setting marks it for reuse: repeats cost 5%
  of the normal price on Sonnet 5.6, new text 25% more. That pays off from the second request.
  The trace keeps normal, cached and stored tokens apart, because each has its own price, and
  shows no cost rather than a wrong one if a price is missing. It also saves the tokens and
  time of each request, so the next profile is measured, not estimated.

- **Ragas for one question, plain code for the rest.** Most Ragas metrics need a reference
  answer (the right tool calls, the right documents), and a recommendation has none.
  Faithfulness fits, because each reason makes claims my log can prove or disprove. Rules a
  few lines of code can check don't need a judge model: code is free and gives the same
  answer every time. Ragas installs about 600 MB, so it is an optional dependency group and
  never reaches the app image. Details in [EVALS.md](EVALS.md).

- **The live prompt is a setting.** `BOOKFINDER_RECOMMENDER_PROMPT` names the file in
  `prompts/`, so the eval can run two versions side by side, and going back to an older
  prompt is one line in `.env` with no code change.

- **Prompt v4 is live because the eval said so, with one override.** On the same 4 windows its
  reasons were better backed by evidence (0.79 against 0.47) and it ran 9 open searches a run
  instead of 1, for 2.6 cents more a run. Two small rule checks dipped, which my own ship rule
  didn't allow. I shipped it anyway and wrote down why in [EVALS.md](EVALS.md). Going back is
  one setting.

- **Recommender runs go through a job queue.** They used to start inside a request or an
  hourly timer, which had four problems: the button waited for the whole run, the button and
  the timer could pay for two runs at once, a failed or empty run was repeated every hour
  with no limit (about $0.15 each), and one database error ended the timer until a restart.
  Now a new book or the button adds a row to `jobs`, and a worker takes it from there: three
  attempts with growing waits, then it is marked failed, shown on /me and pushed to my phone.
  Errors that retrying can't fix (a wrong key) fail at once.
- **The queue is a Postgres table, not a broker.** The book and its job are saved in one
  transaction, so neither can exist without the other. With RabbitMQ or Redis that takes an
  outbox table in Postgres anyway, plus one more server to run. `FOR UPDATE SKIP LOCKED` stops
  two workers taking the same row. At scale: a broker once many services need the same
  events, or once polling and row updates strain the database.
- **Jobs can run twice, so running twice is safe.** A worker holds a job for one minute and
  keeps renewing; if it crashes, the job is taken again. Each claim has its own token, so a
  stuck worker that wakes up late is refused. Claude's answer is saved on the job before it is
  delivered, so a retry doesn't pay again, and delivering the same job twice changes nothing.
  The one gap left: a crash after Claude answers but before that save costs a second run.

- **The recommender is its own service.** Version 1 was one app on purpose: split only when
  there is a reason. There is one now. The agent is slow, costs money and depends on two
  outside APIs, while the shelf must stay fast and up. As its own container it can be down,
  restarted or changed without touching the site, and a deploy waits for a run in progress
  instead of throwing away a paid answer. Search, the shelf and the sync stay together: they
  share the same tables, and splitting them would only add network calls.
- **It asks the web app for books instead of reading the tables.** Two services on the same
  tables can't change apart. The recommender gets books over HTTP and sends picks back, and its
  database login can use the `jobs` table only, so Postgres enforces the rule. The Claude key
  now lives in that container and not in the one the internet reaches.
- **One repo and one Postgres server.** Separate repos and databases pay off when separate
  teams own them. Here they would add work and no safety that the login doesn't already give.
- **`/health/jobs` for the monitor.** The site looks healthy without the recommender, so a
  plain check would never notice it is gone. This one fails when a job has been due for 15
  minutes and nobody has taken it.

- **Phone notifications have a small service of their own.** Pushes used to go out inside
  a visitor's request: a slow ntfy made them wait up to 10 seconds, and a failed push was
  lost. Now the news and its notification are saved in one transaction, and the notifier sends
  it when it can, with six tries over about three hours. This is the weaker case for a split,
  since the service is tiny. It earns its place by being the second consumer of the same
  queue, and it holds no key except the ntfy topic.
- **A repeated ping shows once.** A crash right after sending means the job runs again. ntfy
  replaces a notification that has the same sequence id, so the job id is used as that. When a
  duplicate can't be prevented, make it harmless.

- **One trace follows a request through all three services.** With three containers, "why did
  the picks take so long?" would mean matching up three logs by hand. Now each request that starts
  work gets a trace id. It travels in a header over HTTP and in a column on the job through the
  queue. That column is what keeps the trace whole while a job waits, and a retry shows
  up as one more step in the same trace.
- **OpenTelemetry and Jaeger, not an LLM tracing product.** OpenTelemetry is the standard, so
  the code stays the same if I change the viewer. Langfuse shows prompts and answers better, but
  needs several more servers to host myself, or sends my reading data to another company.
- **Tracing can fail without anyone noticing on the site.** Spans are sent in the background and
  dropped if Jaeger is down. It keeps 1,000 traces in memory only. Page views aren't traced,
  because bots would push the useful traces out. Spans hold titles, counts and timings, never
  visitors' names or notes. Caddy removes any trace id that arrives from the internet.
- **Use the spans the libraries already make.** FastAPI and the Anthropic SDK record requests,
  Claude calls, tokens and tool calls by themselves. I only added jobs, the sync, and what each
  tool asked and found.

- **Break it before a real failure does.** Tests with fakes check the cases I thought of. Killing
  containers at bad moments showed the ones I hadn't: a frozen database took down pages that
  don't use it, and a late job could bring back old picks. The kit is in `chaos/`, and each
  finding is also a small test that runs on every pull request.
- **Fail fast for visitors, be patient for paid work.** When the database is away, a visitor
  hears "try again" after 3 seconds, while a worker holding an answer from Claude keeps trying
  for minutes. The cost of losing the work decides how long to wait.
- **Don't trust the model, check its output.** The agent's checks assume Claude has already been
  tricked. Titles and authors are copied from the catalog, and only the reason is Claude's own
  text, so there is one field to check well instead of three.

- **Security headers live in the app, HSTS in Caddy.** The Content-Security-Policy is set by a
  FastAPI middleware, so tests check it and it holds locally too. The policy is strict because
  the pages only load their own files: two inline `style` attributes moved into CSS to allow it.
  HSTS only means something over HTTPS, so Caddy sets it.

- **A failing vulnerability scan, with a written exception.** The first `pip-audit` run found
  a Pillow bug (a crash in `ImageMath` on a crafted TIFF) with no fixed version yet. The app only
  averages the colour of cover JPEGs and never calls `ImageMath`, so the ID is ignored in a
  file that says why, and CI still fails on anything new. Dependabot proposes the fix when it
  ships.

- **Server patches install themselves, reboots don't.** Unattended security updates run
  nightly, but automatic reboots stay off, so the site never goes down by itself at 3 a.m.
  Key-only SSH is only switched on after checking a key is installed, so the script can't
  lock anyone out.

