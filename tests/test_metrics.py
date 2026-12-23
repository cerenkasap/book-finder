import pytest

from bookfinder.metrics import estimate_cost


def test_estimate_cost() -> None:
    assert estimate_cost(1_000_000, 500_000, 3.0, 15.0) == pytest.approx(10.5)


def test_cached_tokens_have_their_own_price() -> None:
    # 1M read in total: 200k new at $2, 500k from the cache at $0.10, 300k stored at $2.50.
    args = (1_000_000, 0, 2.0, 10.0)
    cached = {"cache_read_tokens": 500_000, "cache_write_tokens": 300_000}
    cost = estimate_cost(
        *args, **cached, cache_read_price_per_million=0.1, cache_write_price_per_million=2.5
    )
    assert cost == pytest.approx(0.4 + 0.05 + 0.75)
    assert estimate_cost(*args, **cached) is None  # a missing price hides the cost
