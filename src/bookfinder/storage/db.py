"""Database connections: a small pool, and short waits when Postgres doesn't answer.

Opening a connection takes about 6 ms, more than most of our queries, so they are reused. The
pool is also a fuse: if Postgres freezes, at most POOL_SIZE requests get stuck in it. Everyone
else is told "try again" within WAIT_SECONDS, and pages that don't need the database stay up.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from contextlib import AbstractContextManager
from functools import lru_cache
from typing import Any

import psycopg
from psycopg_pool import ConnectionPool

logger = logging.getLogger("bookfinder.storage")

# Below the 40 threads FastAPI runs requests on, so a frozen database can't take them all.
POOL_SIZE = 10
WAIT_SECONDS = 3


@lru_cache  # one pool per database login, made on first use
def _pool(url: str) -> ConnectionPool[psycopg.Connection[Any]]:
    return ConnectionPool(
        url,
        min_size=1,
        max_size=POOL_SIZE,
        timeout=WAIT_SECONDS,
        kwargs={"connect_timeout": WAIT_SECONDS},
        # Costs one round trip, and means a database restart is never noticed by a visitor.
        check=ConnectionPool.check_connection,
        open=True,
    )


def connect(url: str) -> AbstractContextManager[psycopg.Connection[Any]]:
    """Use like psycopg.connect: commits at the end of the block, rolls back on an error."""
    return _pool(url).connection()


def through_outage[T](call: Callable[[], T], patience: float = 240) -> T:
    """Keep trying while the database is away. For writes that must not be lost, in workers
    only: never make a visitor wait like this."""
    give_up = time.monotonic() + patience
    wait = 0.5
    while True:
        try:
            return call()
        except psycopg.OperationalError:
            if time.monotonic() + wait > give_up:
                raise
            logger.warning("database not answering, trying again in %.1f s", wait)
        time.sleep(wait)
        wait = min(wait * 2, 10)
