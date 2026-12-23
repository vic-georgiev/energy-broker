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

from .store import BEGINNING, WH_PER_THERM, Interval, Store

SOURCE = "opower"
HOUR = 3600
DAY = 86_400
CORRECTED = timedelta(days=35)


class Meter(NamedTuple):
    """One utility meter and the statistics that carry it."""

    device: str
    quantity: str
    into: str
    back: str | None
    wh_per_unit: float
    cost: str | None = None


METERS = (
    Meter(
        "SMUD",
        "grid",
        r"opower:smud_elec_\w+_energy_consumption",
        r"opower:smud_elec_\w+_energy_return",
        1000,
    ),
    # PG&E changes its prices every month, so its own costs are kept: both tiers and the public
    # purpose surcharge, without the city's tax.
    Meter(
        "PG&E",
        "gas",
        r"opower:pge_gas_\w+_energy_consumption",
        None,
        WH_PER_THERM,
        r"opower:pge_gas_\w+_energy_cost",
    ),
)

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


def _read(hass: HomeAssistant) -> list[tuple[Meter, Sums, Sums, Sums]]:
    known = [one["statistic_id"] for one in list_statistic_ids(hass, statistic_type="sum")]
    since = dt_util.utcnow() - CORRECTED

    def sums(pattern: str | None, since: datetime = since) -> Sums:
        found = [one for one in known if pattern and re.fullmatch(pattern, one)]
        if len(found) != 1:
            return []
        rows = statistics_during_period(hass, since, None, {found[0]}, "hour", None, {"sum"})
        return [(row["start"], row["sum"] or 0.0) for row in rows.get(found[0], [])]

    return [
        (meter, sums(meter.into), sums(meter.back), sums(meter.cost, BEGINNING)) for meter in METERS
    ]


async def sync(hass: HomeAssistant, store: Store) -> int:
    """Bring the utilities up to date; return how many rows were new or revised."""
    found = await get_instance(hass).async_add_executor_job(_read, hass)
    changed = 0
    for meter, into, back, cost in found:
        changed += await store.add_energy(SOURCE, meter.device, intervals(meter, into, back))
        if days := usage(cost):
            changed += await store.add_costs(
                SOURCE,
                meter.device,
                meter.quantity,
                [(datetime.fromtimestamp(start, UTC), paid) for start, (_, paid) in days.items()],
            )
    return changed
