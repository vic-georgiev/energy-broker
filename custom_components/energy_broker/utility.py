"""The utilities' meters, from the statistics Home Assistant's Opower integration keeps.

Opower collects them a day or two late and corrects up to 30 days back.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from typing import NamedTuple

from homeassistant.components.recorder import get_instance
from homeassistant.components.recorder.statistics import (
    list_statistic_ids,
    statistics_during_period,
)
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

from .store import Interval, Store

SOURCE = "opower"
HOUR = 3600
DAY = 86_400
CORRECTED = timedelta(days=35)

# Home Assistant calls the gas figure CCF. PG&E's meter counts whole CCF, and what arrives
# is that count times a factor near 1.07 that changes from month to month: therms.
WH_PER_THERM = 29_307.1


class Meter(NamedTuple):
    """One utility meter and the statistics that carry it."""

    device: str
    quantity: str
    into: str
    back: str | None
    wh_per_unit: float


METERS = (
    Meter(
        "SMUD",
        "grid",
        r"opower:smud_elec_\w+_energy_consumption",
        r"opower:smud_elec_\w+_energy_return",
        1000,
    ),
    Meter("PG&E", "gas", r"opower:pge_gas_\w+_energy_consumption", None, WH_PER_THERM),
)

# PG&E's own prices: both tiers and the public purpose surcharge, without the city's tax.
GAS_COST = r"opower:pge_gas_\w+_energy_cost"

type Sums = Sequence[tuple[float, float]]


def usage(sums: Sums) -> dict[float, tuple[int, float]]:
    """Turn running totals into `{start: (seconds, used)}`; the first only sets the base.

    A total stands for the time until the next one: an hour where the utility gives
    hours, otherwise a day, which daylight saving makes 23 or 25 hours long.
    """
    out: dict[float, tuple[int, float]] = {}
    seconds = HOUR
    for index, (start, total) in enumerate(sums):
        if index + 1 < len(sums):
            seconds = DAY if sums[index + 1][0] - start >= 23 * HOUR else HOUR
        if index:
            out[start] = (seconds, total - sums[index - 1][1])
    return out


def intervals(meter: Meter, into: Sums, back: Sums) -> list[Interval]:
    """One meter's rows, both directions together."""
    returned = usage(back)
    return [
        Interval(
            meter.quantity,
            datetime.fromtimestamp(start, UTC),
            seconds,
            used * meter.wh_per_unit,
            returned.get(start, (seconds, 0.0))[1] * meter.wh_per_unit if meter.back else None,
        )
        for start, (seconds, used) in usage(into).items()
    ]


def _gas(hass: HomeAssistant, start: datetime, end: datetime) -> dict[str, float | None]:
    meter = METERS[1]
    known = [one["statistic_id"] for one in list_statistic_ids(hass, statistic_type="sum")]
    out: dict[str, float | None] = {"therms": None, "cost": None, "until": None}
    for name, pattern in (("therms", meter.into), ("cost", GAS_COST)):
        for one in known:
            if re.fullmatch(pattern, one):
                rows = statistics_during_period(hass, start, end, {one}, "hour", None, {"change"})
                if found := rows.get(one):
                    out[name] = sum(row["change"] or 0.0 for row in found)
                    out["until"] = found[-1]["start"] * 1000
    return out


async def gas(hass: HomeAssistant, start: datetime, end: datetime) -> dict[str, float | None]:
    """Return the gas used between two times, its cost, and the last day PG&E has sent, in ms."""
    return await get_instance(hass).async_add_executor_job(_gas, hass, start, end)


def _read(hass: HomeAssistant) -> list[tuple[Meter, Sums, Sums]]:
    known = [one["statistic_id"] for one in list_statistic_ids(hass, statistic_type="sum")]
    since = dt_util.utcnow() - CORRECTED

    def sums(pattern: str | None) -> Sums:
        found = [one for one in known if pattern and re.fullmatch(pattern, one)]
        if len(found) != 1:
            return []
        rows = statistics_during_period(hass, since, None, {found[0]}, "hour", None, {"sum"})
        return [(row["start"], row["sum"] or 0.0) for row in rows.get(found[0], [])]

    return [(meter, sums(meter.into), sums(meter.back)) for meter in METERS]


async def sync(hass: HomeAssistant, store: Store) -> int:
    """Bring the utilities up to date; return how many rows were new or revised."""
    found = await get_instance(hass).async_add_executor_job(_read, hass)
    return sum(
        [
            await store.add_energy(SOURCE, meter.device, intervals(meter, into, back))
            for meter, into, back in found
        ]
    )
