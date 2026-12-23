"""The hours as Home Assistant's statistics, in a real recorder."""

from __future__ import annotations

from datetime import datetime, timedelta
from unittest.mock import patch

import pytest
from homeassistant.components.recorder import get_instance
from homeassistant.components.recorder.statistics import (
    list_statistic_ids,
    statistics_during_period,
)
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

from custom_components.energy_broker import statistics
from custom_components.energy_broker.store import Hour, Series

POOL = Series("house", "MAIN 40", "circuit 30/32", "Pool", (30, 32))
COST = Series("house", "house", "cost", "Grid cost")
BATTERY = Series("house", "MAIN 40", "circuit 1/3", "Battery", (1, 3))


class Record:
    """Ten days of hours; each circuit's energy can be revised."""

    def __init__(self) -> None:
        end = dt_util.utcnow().replace(minute=0, second=0, microsecond=0)
        self.starts = [end - timedelta(hours=hour) for hour in range(240, 0, -1)]
        self.used = {1: [1.0] * 240, 2: [0.5] * 240}

    async def hour_series(self) -> dict[int, Series]:
        return {1: POOL, 2: BATTERY}

    async def hours(self, since: datetime, series: int | None = None) -> dict[int, list[Hour]]:
        out: dict[int, list[Hour]] = {}
        for number, used in self.used.items():
            total = 0.0
            for start, one in zip(self.starts, used, strict=True):
                total += one
                if start >= since and series in (None, number):
                    out.setdefault(number, []).append(Hour(start, one, one / 2, total, total / 2))
        return out


async def sync(hass: HomeAssistant, record: Record) -> int:
    """Send the hours, and wait until the recorder has them all."""
    sent = await statistics.sync(hass, record)
    await hass.async_add_executor_job(get_instance(hass).block_till_done)
    return sent


async def held(hass: HomeAssistant, name: str) -> list[float]:
    rows = await get_instance(hass).async_add_executor_job(
        statistics_during_period,
        hass,
        statistics.BEGINNING,
        None,
        {f"energy_broker:{name}"},
        "hour",
        None,
        {"sum"},
    )
    return [row["sum"] for row in rows.get(f"energy_broker:{name}", [])]


@pytest.mark.usefixtures("recorder_mock")
async def test_sends_only_what_differs(hass: HomeAssistant) -> None:
    record = Record()
    assert await sync(hass, record) == 3 * 240
    assert (await held(hass, "main_40_30_32"))[-1] == 240
    assert (await held(hass, "battery_discharged"))[-1] == 60
    assert await sync(hass, record) == 0
    # The last hour is revised.
    record.used[1][-1] = 2.0
    assert await sync(hass, record) == 1
    assert (await held(hass, "main_40_30_32"))[-2:] == [239, 241]
    # An hour long past is revised: every total after it moves.
    record.used[1][9] = 3.0
    assert await sync(hass, record) == 231
    assert (await held(hass, "main_40_30_32"))[8:11] == [9, 12, 13]
    assert await sync(hass, record) == 0


@pytest.mark.usefixtures("recorder_mock")
async def test_cost_is_in_dollars(hass: HomeAssistant) -> None:
    record = Record()
    record.used = {0: [0.25] * 240}
    with patch.object(record, "hour_series", return_value={0: COST}):
        assert await sync(hass, record) == 2 * 240
    assert (await held(hass, "grid_cost"))[-1] == 60
    assert (await held(hass, "grid_credit"))[-1] == 30
    found = await get_instance(hass).async_add_executor_job(list_statistic_ids, hass)
    assert {one["statistics_unit_of_measurement"] for one in found} == {"USD"}
