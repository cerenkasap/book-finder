import pytest

from bookfinder.metrics import estimate_cost


def test_estimate_cost() -> None:
    assert estimate_cost(1_000_000, 500_000, 3.0, 15.0) == pytest.approx(10.5)
