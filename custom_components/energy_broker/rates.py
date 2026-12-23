"""SMUD's residential rate plans: what a kWh costs, hour by hour.

From Rate Schedules R-TOD and SSR. A home with solar must be on a time-of-day plan. During a
Critical Peak event SMUD adds the event price, which this does not know about.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import date, datetime, timedelta
from enum import StrEnum
from functools import lru_cache
from typing import NamedTuple

from homeassistant.util import dt as dt_util

HOUR = timedelta(hours=1)
SUMMER = range(6, 10)
# SMUD has set its prices up to here.
KNOWN_UNTIL = date(2027, 12, 31)


class Period(StrEnum):
    """What SMUD calls the time of day."""

    OFF_PEAK = "off_peak"
    MID_PEAK = "mid_peak"
    PEAK = "peak"


class Rate(NamedTuple):
    """An hour's prices, in dollars per kWh from and to the grid."""

    period: Period
    buy: float
    sell: float


class Prices(NamedTuple):
    """A plan's prices from a date on, by period; there is no mid-peak in winter."""

    since: date
    winter: dict[Period, float]
    summer: dict[Period, float]


def _prices(since: date, winter: tuple[float, float], summer: tuple[float, float, float]) -> Prices:
    return Prices(
        since,
        dict(zip((Period.OFF_PEAK, Period.PEAK), winter, strict=True)),
        dict(zip((Period.OFF_PEAK, Period.MID_PEAK, Period.PEAK), summer, strict=True)),
    )


class Plan(NamedTuple):
    """A plan the house is on from a day on, and what says so: 'utility', 'bill' or 'assumed'."""

    since: date
    name: str
    confirmed: str


DEFAULT_PLAN = "time_of_day"
# SMUD's rate categories.
CODES = {"RT02": DEFAULT_PLAN, "RTC1": "critical_peak", "RTL1": "low_use"}
PLANS = {
    DEFAULT_PLAN: (
        _prices(date(2025, 5, 1), (0.1248, 0.1724), (0.1505, 0.2077, 0.3655)),
        _prices(date(2026, 1, 1), (0.1285, 0.1776), (0.1550, 0.2139, 0.3765)),
        _prices(date(2027, 1, 1), (0.1324, 0.1829), (0.1596, 0.2203, 0.3878)),
    ),
    # Two cents less in summer outside the peak. SMUD reviews that every year.
    "critical_peak": (
        _prices(date(2026, 1, 1), (0.1285, 0.1776), (0.1350, 0.1939, 0.3765)),
        _prices(date(2027, 1, 1), (0.1324, 0.1829), (0.1396, 0.2003, 0.3878)),
    ),
    "low_use": (
        _prices(date(2026, 1, 1), (0.1654, 0.2148), (0.1920, 0.2514, 0.4154)),
        _prices(date(2027, 1, 1), (0.1718, 0.2231), (0.1993, 0.2610, 0.4314)),
    ),
}
EXPORT = ((date(2022, 3, 1), 0.074), (date(2026, 6, 1), 0.096))


@lru_cache(maxsize=8)
def holidays(year: int) -> frozenset[date]:
    """Return the days SMUD counts as off-peak. One on a weekend does not move."""

    def nth(month: int, weekday: int, number: int) -> date:
        first = date(year, month, 1)
        return first + timedelta(days=(weekday - first.weekday()) % 7 + 7 * (number - 1))

    monday, thursday = 0, 3
    return frozenset(
        (
            date(year, 1, 1),
            nth(1, monday, 3),
            nth(2, monday, 3),
            nth(6, monday, 1) - timedelta(days=7),
            date(year, 6, 19),
            date(year, 7, 4),
            nth(9, monday, 1),
            nth(10, monday, 2),
            date(year, 11, 11),
            nth(11, thursday, 4),
            date(year, 12, 25),
        )
    )


def plan_on(plans: Sequence[Plan], day: date) -> Plan:
    """Return the plan that holds on a day; before the first one, that one."""
    return ([one for one in plans if one.since <= day] or [plans[0]])[-1]


def rate(plans: Sequence[Plan], at: datetime) -> Rate:
    """Return the prices that hold at a time, by plans from the oldest to the newest."""
    local = dt_util.as_local(at)
    day = local.date()
    summer = day.month in SUMMER
    if day.weekday() >= 5 or day in holidays(day.year) or local.hour < 12:
        period = Period.OFF_PEAK
    elif 17 <= local.hour < 20:
        period = Period.PEAK
    else:
        period = Period.MID_PEAK if summer else Period.OFF_PEAK
    every = PLANS[plan_on(plans, day).name]
    prices = [one for one in every if one.since <= day] or every[:1]
    sell = [price for since, price in EXPORT if since <= day] or [0.0]
    return Rate(period, (prices[-1].summer if summer else prices[-1].winter)[period], sell[-1])


@lru_cache(maxsize=2)
def next_change(plans: tuple[Plan, ...], hour: datetime) -> datetime:
    """Return when the prices after this full hour are different ones."""
    now, later = rate(plans, hour), hour + HOUR
    while rate(plans, later) == now:
        later += HOUR
    return later
