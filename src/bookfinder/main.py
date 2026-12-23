"""App entry point: build the services, start the background jobs, mount the routes.

Where things live:
  services.py  what the app holds while running (stores, clients)
  jobs.py      Hardcover sync and the recommender, off the request path
  shelf.py     what visitors may see on the public shelf
  routes/      one small file per area of the HTTP API
  static/      the two pages: shelf (public) and me (private), as HTML, CSS and JS
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Request, Response
from fastapi.staticfiles import StaticFiles

from bookfinder.config import settings
from bookfinder.jobs import recommend_forever, sync_forever
from bookfinder.routes import picks, reading_log, recommend, search, shelf, suggestions
from bookfinder.services import build_services

logger = logging.getLogger("bookfinder")


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncGenerator[None]:
    services = app.state.services = build_services()
    tasks: list[asyncio.Task[None]] = []
    if services.hardcover and services.sync_status.auto_minutes:
        tasks.append(asyncio.create_task(sync_forever(services, services.sync_status.auto_minutes)))
    if services.anthropic and settings.recommend_min_days is not None:
        tasks.append(asyncio.create_task(recommend_forever(services, settings.recommend_min_days)))
    yield
    for t in tasks:
        t.cancel()


app = FastAPI(title="Book Finder", version="0.1.0", lifespan=lifespan)
for module in (search, reading_log, shelf, suggestions, recommend, picks):
    app.include_router(module.router)
# The pages' CSS and JS. The HTML itself is served by the routes, which fill in a few tags.
app.mount("/static", StaticFiles(directory=Path(__file__).parent / "static"), name="static")


@app.middleware("http")
async def log_latency(
    request: Request, call_next: Callable[[Request], Awaitable[Response]]
) -> Response:
    start = time.perf_counter()
    response = await call_next(request)
    ms = (time.perf_counter() - start) * 1000
    logger.info("request path=%s status=%s ms=%.1f", request.url.path, response.status_code, ms)
    return response
