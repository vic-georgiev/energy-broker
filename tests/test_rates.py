"""SMUD's prices, by the hour."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import date, datetime
from zoneinfo import ZoneInfo

import pytest
from homeassistant.util import dt as dt_util

from custom_components.energy_broker.rates import PLANS, Period, Plan, holidays, next_change, rate

HERE = ZoneInfo("America/Los_Angeles")
TIME_OF_DAY = (Plan(date(2000, 1, 1), "time_of_day", "assumed"),)


@pytest.fixture(autouse=True)
def at_home() -> Iterator[None]:
    before = dt_util.get_default_time_zone()
    dt_util.set_default_time_zone(HERE)
    yield
    dt_util.set_default_time_zone(before)


@pytest.mark.parametrize(
    ("at", "period", "buy"),
    [
        ((2026, 12, 22, 16), Period.OFF_PEAK, 0.1285),
        ((2026, 12, 22, 17), Period.PEAK, 0.1776),
        ((2026, 12, 22, 20), Period.OFF_PEAK, 0.1285),
        ((2026, 12, 19, 18), Period.OFF_PEAK, 0.1285),  # a Saturday
        ((2026, 11, 11, 18), Period.OFF_PEAK, 0.1285),  # Veterans Day
        ((2026, 7, 7, 11), Period.OFF_PEAK, 0.1550),
        ((2026, 7, 7, 12), Period.MID_PEAK, 0.2139),
        ((2026, 7, 7, 19), Period.PEAK, 0.3765),
        ((2026, 7, 7, 23), Period.MID_PEAK, 0.2139),
        ((2026, 7, 3, 18), Period.PEAK, 0.3765),  # the 4th on a Saturday moves nothing
        ((2027, 1, 4, 18), Period.PEAK, 0.1829),
    ],
)
def test_time_of_day(at: tuple[int, int, int, int], period: Period, buy: float) -> None:
    found = rate(TIME_OF_DAY, datetime(*at, tzinfo=HERE))
    assert found == (period, buy, 0.096 if at >= (2026, 6) else 0.074)


def test_holidays() -> None:
    assert sorted(holidays(2026)) == [
        date(2026, 1, 1),
        date(2026, 1, 19),
        date(2026, 2, 16),
        date(2026, 5, 25),
        date(2026, 6, 19),
        date(2026, 7, 4),
        date(2026, 9, 7),
        date(2026, 10, 12),
        date(2026, 11, 11),
        date(2026, 11, 26),
        date(2026, 12, 25),
    ]


def test_every_plan_has_every_price() -> None:
    for plan in PLANS:
        for month in range(1, 13):
            for hour in range(24):
                assert (
                    rate(
                        [TIME_OF_DAY[0]._replace(name=plan)],
                        datetime(2026, month, 8, hour, tzinfo=HERE),
                    ).buy
                    > 0
                )


def test_next_change() -> None:
    assert next_change(TIME_OF_DAY, datetime(2026, 12, 22, 17, tzinfo=HERE)) == datetime(
        2026, 12, 22, 20, tzinfo=HERE
    )
    # Christmas is a Friday, so nothing changes until Monday.
    assert next_change(TIME_OF_DAY, datetime(2026, 12, 24, 20, tzinfo=HERE)) == datetime(
        2026, 12, 28, 17, tzinfo=HERE
    )


def test_a_new_plan_leaves_the_past_alone() -> None:
    plans = (*TIME_OF_DAY, Plan(date(2026, 7, 7), "low_use", "bill"))
    assert rate(plans, datetime(2026, 7, 6, 23, tzinfo=HERE)).buy == 0.2139
    assert rate(plans, datetime(2026, 7, 7, 0, tzinfo=HERE)).buy == 0.1920
