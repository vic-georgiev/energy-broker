"""Copying the metered energy: which stretch is asked for, and what is stored."""

from __future__ import annotations

import sys
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import ModuleType, SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest
from homeassistant.components.recorder import get_instance
from homeassistant.components.recorder.models import StatisticMeanType
from homeassistant.components.recorder.statistics import async_add_external_statistics
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

from custom_components.energy_broker import span_cloud, utility

from .panel import adapter, runtime

LINK = "custom_components.span_panel.cloud.link"
HISTORY = "custom_components.span_panel.cloud.span_client.cloud_history"


class Kept:
    """Stands in for the database."""

    def __init__(self, end: datetime | None = None) -> None:
        self.end = end
        self.rows: dict[str, list[Any]] = {}
        self.named: list[Any] = []
        self.costs: list[Any] = []

    async def latest_energy(self, *_: Any) -> datetime | None:
        return self.end

    async def ids(self, wanted: Any) -> None:
        self.named += wanted

    async def add_energy(self, _source: str, device: str, rows: list[Any]) -> int:
        self.rows.setdefault(device, []).extend(rows)
        return len(rows)

    async def add_costs(self, *costs: Any) -> int:
        self.costs.append(costs)
        return len(costs[-1])


@pytest.mark.parametrize(
    ("behind", "asked"),
    [
        (None, span_cloud.KEPT),
        (timedelta(hours=6), timedelta(hours=30)),
        (timedelta(days=90), span_cloud.KEPT),
    ],
)
async def test_continues_where_the_record_ends(
    hass: HomeAssistant, freezer: Any, behind: timedelta | None, asked: timedelta
) -> None:
    freezer.move_to("2026-12-22 20:00:00+00:00")
    now = dt_util.utcnow()
    windows: list[tuple[int, int]] = []

    async def fetch_history(start: int, end: int, resolution: str, zone: str) -> Any:
        assert (resolution, zone) == ("minutely", hass.config.time_zone)
        windows.append((start, end))
        bucket = SimpleNamespace(start_ms=start, end_ms=start + 60_000, values={"import": 0.5})
        return {"circuit-1": {start: bucket}}, {"circuit-1": ("Pool", (1, 3))}

    @asynccontextmanager
    async def linked(*_: Any) -> Any:
        yield SimpleNamespace(client=SimpleNamespace(fetch_history=fetch_history))

    link, history = ModuleType(LINK), ModuleType(HISTORY)
    link.async_linked_cloud_panel, link.cloud_account = linked, lambda _entry: object()
    history.Resolution = SimpleNamespace(MINUTELY="minutely")
    kept = Kept(now - behind if behind else None)
    entry: Any = SimpleNamespace(runtime_data=runtime(adapter()))
    parents = {
        name: ModuleType(name)
        for name in (
            "custom_components.span_panel",
            "custom_components.span_panel.cloud",
            "custom_components.span_panel.cloud.span_client",
        )
    }
    with patch.dict(sys.modules, {**parents, LINK: link, HISTORY: history}):
        changed = await span_cloud.sync(hass, entry, kept, timedelta(days=1))

    assert windows[0][0] == int((now - asked).timestamp() * 1000)
    assert windows[-1][1] == int(now.timestamp() * 1000)
    assert all(one[1] == following[0] for one, following in zip(windows, windows[1:], strict=False))
    assert changed == len(windows)
    ((device, rows),) = kept.rows.items()
    assert "_" not in device
    assert rows[0].wh_in == 500.0
    assert kept.named[0][2:] == ("circuit-1", "Pool", (1, 3))


@pytest.mark.usefixtures("recorder_mock")
async def test_utilities_from_home_assistant_statistics(hass: HomeAssistant) -> None:
    start = dt_util.utcnow().replace(minute=0, second=0, microsecond=0) - timedelta(hours=5)
    for kind, step in (
        ("smud_elec_123_energy_consumption", 2.0),
        ("smud_elec_123_energy_return", 0.5),
        ("pge_gas_123_energy_cost", 5.0),
    ):
        async_add_external_statistics(
            hass,
            {
                "mean_type": StatisticMeanType.NONE,
                "has_sum": True,
                "name": kind,
                "source": "opower",
                "statistic_id": f"opower:{kind}",
                "unit_class": None if kind.endswith("cost") else "energy",
                "unit_of_measurement": None if kind.endswith("cost") else "kWh",
            },
            [
                {"start": start + timedelta(hours=hour), "state": step, "sum": step * (hour + 1)}
                for hour in range(4)
            ],
        )
    await get_instance(hass).async_block_till_done()
    kept = Kept()
    assert await utility.sync(hass, kept) == 6
    assert kept.rows["PG&E"] == []
    assert [row[1:] for row in kept.rows["SMUD"]] == [
        (datetime.fromtimestamp(start.timestamp() + 3600 * hour, UTC), 3600, 2000.0, 500.0)
        for hour in (1, 2, 3)
    ]
    ((*meter, costs),) = kept.costs
    assert meter == ["opower", "PG&E", "gas"]
    assert costs == [(start + timedelta(hours=hour), 5.0) for hour in (1, 2, 3)]
