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
) -> float:
    return (
        input_tokens * input_price_per_million + output_tokens * output_price_per_million
    ) / 1_000_000
