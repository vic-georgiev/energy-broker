"""The hourly energy as Home Assistant statistics, which its Energy dashboard reads."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime, timedelta

from homeassistant.components.recorder import get_instance
from homeassistant.components.recorder.models import (
    StatisticData,
    StatisticMeanType,
    StatisticMetaData,
)
from homeassistant.components.recorder.statistics import (
    async_add_external_statistics,
    statistics_during_period,
)
from homeassistant.const import UnitOfEnergy
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util
from homeassistant.util import slugify
from homeassistant.util.unit_conversion import EnergyConverter

from .power import names
from .store import BATTERY_NAME, Hour, Series, Store

DOMAIN = "energy_broker"
RECENT = timedelta(days=3)
BEGINNING = datetime(2000, 1, 1, tzinfo=dt_util.UTC)
SAME_KWH = 0.001


def describe(series: Sequence[Series]) -> dict[tuple[Series, bool], tuple[str, str]]:
    """Return the statistic's id and name for each series and direction (True is out)."""
    out = {}
    for one, name in names(series).items():
        if one.name == BATTERY_NAME:
            out[one, False] = ("battery_charged", "Battery charged")
            out[one, True] = ("battery_discharged", "Battery discharged")
        elif one.spaces:
            out[one, False] = (slugify(f"{one.device} {'_'.join(map(str, one.spaces))}"), name)
        else:
            out[one, False] = (one.quantity, name)
    return {key: (f"{DOMAIN}:{found}", name) for key, (found, name) in out.items()}


async def _held(
    hass: HomeAssistant, statistic: str | None, ids: set[str], since: datetime
) -> dict[str, dict[float, float]]:
    """Return the running totals Home Assistant has, by statistic and start."""
    rows = await get_instance(hass).async_add_executor_job(
        statistics_during_period,
        hass,
        since,
        None,
        {statistic} if statistic else ids,
        "hour",
        {"energy": UnitOfEnergy.KILO_WATT_HOUR},
        {"sum"},
    )
    return {
        one: {row["start"]: total for row in found if (total := row.get("sum")) is not None}
        for one, found in rows.items()
    }


async def sync(hass: HomeAssistant, store: Store) -> int:
    """Send Home Assistant the hours it lacks or holds differently; return how many."""
    since = dt_util.utcnow().replace(minute=0, second=0, microsecond=0) - RECENT
    series = await store.hour_series()
    recent = await store.hours(since)
    statistics = describe(list(series.values()))
    held = await _held(hass, None, {one for one, _ in statistics.values()}, since)
    sent = 0
    for number, one in series.items():
        everything: list[Hour] | None = None
        for back in (False, True):
            if (one, back) not in statistics:
                continue
            statistic, name = statistics[one, back]
            rows, has = recent.get(number, []), held.get(statistic, {})
            # A total that already differs where the recent hours begin: the past changed.
            if (
                not rows
                or abs(has.get(rows[0].start.timestamp(), -1) - rows[0].total(back)) > SAME_KWH
            ):
                if everything is None:
                    everything = (await store.hours(BEGINNING, number)).get(number, [])
                rows = everything
                has = (await _held(hass, statistic, set(), BEGINNING)).get(statistic, {})
            new = [
                StatisticData(start=row.start, state=row.used(back), sum=row.total(back))
                for row in rows
                if abs(has.get(row.start.timestamp(), -1) - row.total(back)) > SAME_KWH
            ]
            if not new:
                continue
            async_add_external_statistics(
                hass,
                StatisticMetaData(
                    mean_type=StatisticMeanType.NONE,
                    has_sum=True,
                    name=name,
                    source=DOMAIN,
                    statistic_id=statistic,
                    unit_class=EnergyConverter.UNIT_CLASS,
                    unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
                ),
                new,
            )
            # One at a time, so that the recorder keeps up with everything else.
            await get_instance(hass).async_block_till_done()
            sent += len(new)
    return sent
