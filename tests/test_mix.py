"""What a kWh used in the house cost."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from custom_components.energy_broker.mix import CAPACITY, RETURNED, Flow, used_prices

START = datetime(2026, 12, 1, tzinfo=UTC)


def prices(*hours: tuple[float | None, ...]) -> list[float]:
    """Hours of (price, bought, sold, solar, charged, discharged)."""
    return [
        price
        for _, price in used_prices(
            Flow(START + timedelta(hours=number), *hour) for number, hour in enumerate(hours)
        )
    ]


def test_grid_and_solar() -> None:
    assert prices(
        (0.20, 2.0, 0.0, 0.0, None, None),
        (0.20, 1.0, 0.0, 3.0, None, None),
        (0.20, 1.0, 2.0, 3.0, None, None),  # two of the three were sold
        (0.20, 1.0, 0.0, None, None, None),  # not known, so the grid's price
    ) == pytest.approx([0.20, 0.05, 0.10, 0.20])


def test_the_battery_brings_the_cheap_price_to_the_peak() -> None:
    found = prices((0.10, 5.0, 0.0, 0.0, 4.0, 0.0), (0.40, 0.0, 0.0, 0.0, 0.0, 1.0))
    assert found == pytest.approx([0.10, 0.10 / RETURNED])


def test_what_the_battery_uses_itself_is_not_passed_on() -> None:
    fill = [(0.10, 5.0, 0.0, 0.0, 5.0, 0.0)] * 10
    found = prices(*fill, (0.40, 0.0, 0.0, 0.0, 0.0, CAPACITY))
    assert found[-1] == pytest.approx(0.10 / RETURNED)


def test_sold_from_the_battery_is_not_the_houses_cost() -> None:
    found = prices((0.10, 5.0, 0.0, 0.0, 5.0, 0.0), (0.40, 0.0, 3.0, 0.0, 0.0, 4.0))
    assert found[-1] == pytest.approx(0.10 / RETURNED)
