"""App entry point: build the services, start the background jobs, mount the routes.

Where things live:
  services.py  what the app holds while running (stores, clients)
  jobs.py      Hardcover sync and the recommender, off the request path
  worker.py    takes jobs from the queue, with retries
  recommend_job.py, recommender_service.py  the recommender, which runs as its own service
  notifier_service.py  phone notifications, also a service of its own
  tracing.py   follows one request through all the services
  shelf.py     what visitors may see on the public shelf
  routes/      one small file per area of the HTTP API
  static/      the two pages: shelf (public) and me (private), as HTML, CSS and JS
"""

from __future__ import annotations

import asyncio
import logging
import threading
import time
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import asynccontextmanager
from pathlib import Path

import psycopg
from fastapi import FastAPI, Request, Response
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles

from bookfinder import tracing
from bookfinder.jobs import start_local_workers, sync_forever
from bookfinder.routes import internal, picks, reading_log, recommend, search, shelf, suggestions
from bookfinder.security_headers import add_security_headers
from bookfinder.services import build_services

logger = logging.getLogger("bookfinder")


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncGenerator[None]:
    tracing.setup("web")
    services = app.state.services = build_services()
    tasks: list[asyncio.Task[None]] = []
    if services.hardcover and services.sync_status.auto_minutes:
        tasks.append(asyncio.create_task(sync_forever(services, services.sync_status.auto_minutes)))
    stop = threading.Event()
    start_local_workers(services, stop)
    yield
    stop.set()
    for t in tasks:
        t.cancel()


app = FastAPI(
    title="Book Finder",
    version="0.1.0",
    lifespan=lifespan,
    # FastAPI makes one span per request by itself, joining the caller's trace if it sent one.
    telemetry={"exclude": tracing.not_worth_tracing, "operation_spans": False},
)
for module in (search, reading_log, shelf, suggestions, recommend, picks, internal):
    app.include_router(module.router)
# The pages' CSS and JS. The HTML itself is served by the routes, which fill in a few tags.
app.mount("/static", StaticFiles(directory=Path(__file__).parent / "static"), name="static")


@app.exception_handler(psycopg.OperationalError)
async def database_away(request: Request, exc: psycopg.OperationalError) -> JSONResponse:
    logger.error("database not answering path=%s: %s", request.url.path, exc)
    return JSONResponse(
        {"detail": "The library is taking a short break. Please try again in a minute."},
        status_code=503,
        headers={"Retry-After": "30"},
    )


app.middleware("http")(add_security_headers)


@app.middleware("http")
async def log_latency(
    request: Request, call_next: Callable[[Request], Awaitable[Response]]
) -> Response:
    start = time.perf_counter()
    response = await call_next(request)
    ms = (time.perf_counter() - start) * 1000
    logger.info("request path=%s status=%s ms=%.1f", request.url.path, response.status_code, ms)
    return response
