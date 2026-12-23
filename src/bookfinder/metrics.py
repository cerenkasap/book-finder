"""LLMOps helpers: latency and cost tracking.

Prices are passed in (from config/env), never hardcoded, because they change.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Generator
from contextlib import contextmanager

logger = logging.getLogger("bookfinder")


@contextmanager
def timed(name: str) -> Generator[None]:
    start = time.perf_counter()
    try:
        yield
    finally:
        ms = (time.perf_counter() - start) * 1000
        logger.info("timing name=%s ms=%.1f", name, ms)


def estimate_cost(
    input_tokens: int,
    output_tokens: int,
    input_price_per_million: float,
    output_price_per_million: float,
    *,
    cache_read_tokens: int = 0,
    cache_write_tokens: int = 0,
    cache_read_price_per_million: float | None = None,
    cache_write_price_per_million: float | None = None,
) -> float | None:
    """Dollars for a run. ``input_tokens`` includes the cached ones, which have their own prices.

    None when tokens were cached but their price isn't set: no number beats a wrong one.
    """
    total = (
        (input_tokens - cache_read_tokens - cache_write_tokens) * input_price_per_million
        + output_tokens * output_price_per_million
    )  # fmt: skip
    for tokens, price in (
        (cache_read_tokens, cache_read_price_per_million),
        (cache_write_tokens, cache_write_price_per_million),
    ):
        if tokens and price is None:
            return None
        total += tokens * (price or 0)
    return total / 1_000_000
