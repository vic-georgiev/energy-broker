"""The costs a dashboard asks for."""

from __future__ import annotations

from datetime import timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from homeassistant.components.recorder import get_instance
from homeassistant.components.recorder.models import StatisticMeanType
from homeassistant.components.recorder.statistics import async_add_external_statistics
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.setup import async_setup_component
from homeassistant.util import dt as dt_util
from pytest_homeassistant.common import MockConfigEntry

from custom_components.energy_broker import costs
from custom_components.energy_broker.store import Series

POOL = Series("house", "MAIN 40", "circuit 30/32", "Pool", (30, 32))
TWIN = Series("house", "MAIN 16", "circuit 5", "Pool", (5,))
BATTERY = Series("house", "MAIN 40", "circuit 1/3", "Battery", (1, 3))


class Kept:
    """A database that holds three circuits, or is away."""

    def __init__(self, away: bool = False) -> None:
        self.away = away
        self.asked: tuple[Any, ...] = ()

    async def costs(self, *asked: Any) -> Any:
        if self.away:
            raise ConnectionRefusedError
        self.asked = asked
        return {"load": 5.0}, [
            (POOL, "off_peak", 2.0, 0.26, 0.0),
            (POOL, "peak", 1.0, 0.18, 0.05),
            (TWIN, "peak", 1.0, 0.18, 0.05),
            (BATTERY, "off_peak", 9.0, 1.0, 0.0),
        ]


async def ask(hass: HomeAssistant, hass_ws_client: Any, store: Kept | None) -> Any:
    assert await async_setup_component(hass, "websocket_api", {})
    await costs.register(hass)
    if store:
        entry = MockConfigEntry(domain=costs.DOMAIN, state=ConfigEntryState.LOADED)
        entry.add_to_hass(hass)
        entry.runtime_data = SimpleNamespace(store=store)
    now = dt_util.utcnow().replace(minute=0, second=0, microsecond=0)
    client = await hass_ws_client(hass)
    await client.send_json_auto_id(
        {
            "type": "energy_broker/costs",
            "start": (now - timedelta(hours=3)).isoformat(),
            "end": now.isoformat(),
        }
    )
    return await client.receive_json()


@pytest.mark.usefixtures("recorder_mock")
async def test_circuits_by_period_and_gas(hass: HomeAssistant, hass_ws_client: Any) -> None:
    start = dt_util.utcnow().replace(minute=0, second=0, microsecond=0) - timedelta(hours=5)
    for kind, step in (("consumption", 2.0), ("cost", 5.0)):
        async_add_external_statistics(
            hass,
            {
                "mean_type": StatisticMeanType.NONE,
                "has_sum": True,
                "name": kind,
                "source": "opower",
                "statistic_id": f"opower:pge_gas_123_energy_{kind}",
                "unit_class": None,
                "unit_of_measurement": None,
            },
            [
                {"start": start + timedelta(hours=hour), "state": step, "sum": step * (hour + 1)}
                for hour in range(4)
            ],
        )
    await hass.async_add_executor_job(get_instance(hass).block_till_done)
    store = Kept()
    result = (await ask(hass, hass_ws_client, store))["result"]
    assert result["house"] == {"load": 5.0}
    assert result["gas"] == {
        "therms": 4.0,
        "cost": 10.0,
        "until": (start + timedelta(hours=3)).timestamp() * 1000,
    }
    assert [one["name"] for one in result["circuits"]] == ["Pool (30/32)", "Pool (5)"]
    assert result["circuits"][0] | {"name": ""} == {
        "name": "",
        "kwh": 3.0,
        "extra": 0.05,
        "cost": {"off_peak": 0.26, "peak": 0.18},
    }
    assert store.asked[2] == hass.config.time_zone


@pytest.mark.usefixtures("recorder_mock")
@pytest.mark.parametrize("store", [None, Kept(away=True)])
async def test_says_when_there_is_nothing(
    hass: HomeAssistant, hass_ws_client: Any, store: Kept | None
) -> None:
    assert not (await ask(hass, hass_ws_client, store))["success"]
