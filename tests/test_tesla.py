"""The Powerwall, over the entities of the TEDAPI integration."""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable
from datetime import timedelta
from typing import Any

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir
from homeassistant.util import dt as dt_util
from pytest_homeassistant.common import MockConfigEntry

from custom_components.energy_broker import DOMAIN, NOTICE_AFTER, Broker
from custom_components.energy_broker.events import BATTERY_HELD, GRID_SERVICE, OUTAGE
from custom_components.energy_broker.minutes import QUIET
from custom_components.energy_broker.tesla import DEVICE, SOURCE

from .panel import publish
from .test_broker import (  # noqa: F401 - fixtures
    Database,
    broker,
    config_folder,
    database,
    grid_sensor,
    step,
)

KWH = {"unit_of_measurement": "kWh"}
type Set = Callable[..., None]


@pytest.fixture
async def tesla(hass: HomeAssistant, broker: Broker) -> AsyncIterator[Set]:  # noqa: F811
    """Give what sets a TEDAPI entity's state, by translation key."""
    entry = MockConfigEntry(domain="tesla_tedapi")
    entry.add_to_hass(hass)
    devices, entities = dr.async_get(hass), er.async_get(hass)

    def set_state(
        key: str, state: str, domain: str = "sensor", unit: str | None = None, **attributes: Any
    ) -> None:
        device = unit and devices.async_get_or_create(
            config_entry_id=entry.entry_id,
            identifiers={("tesla_tedapi", f"secret-{unit}")},
            model=unit.split("/")[0],
        )
        entity = entities.async_get_or_create(
            domain,
            "tesla_tedapi",
            f"secret-{key}-{unit}",
            translation_key=key,
            config_entry=entry,
            device_id=device.id if device else None,
        )
        hass.states.async_set(entity.entity_id, state, attributes)

    yield set_state
    # Its last write must still meet the stand-in for the database.
    assert await hass.config_entries.async_unload(broker.config_entry.entry_id)


def recorded(broker: Broker, database: Database) -> dict[str, list[float]]:  # noqa: F811
    """Give Tesla's readings by quantity, from what waits in the broker."""
    known = list(broker._known)
    found: dict[str, list[float]] = {}
    for batch in broker.buffer._batches:
        for series, value in zip(batch.series, batch.value, strict=True):
            if known[series].source == SOURCE:
                assert known[series].device == DEVICE
                found.setdefault(known[series].quantity, []).append(value)
    return found


async def test_an_idle_battery_is_not_silent(
    hass: HomeAssistant,
    broker: Broker,  # noqa: F811
    database: Database,  # noqa: F811
    tesla: Set,
    freezer: Any,
) -> None:
    """An hour at 0 W: nothing changes, but every report counts."""
    for poll in range(121):
        tesla("battery_power", "0.0", unit_of_measurement="W")
        tesla("battery_soe", "84.9", unit_of_measurement="%")
        for _ in range(6):  # the broker looks more often than Tesla reports
            broker.listen()
            broker.report()
            freezer.tick(5)
        assert dt_util.utcnow().timestamp() - broker._tesla.last == 30, poll
    found = recorded(broker, database)
    assert found == {"battery_power": [0.0] * 121, "battery_soe": [84.9]}
    assert ir.async_get(hass).async_get_issue(DOMAIN, "tesla_silent") is None


def test_two_missed_reports_are_no_silence() -> None:
    assert QUIET["tesla"] >= 3 * 30 + 10
    assert QUIET["span_local"] == 60


async def test_units_and_values_that_are_none(
    broker: Broker,  # noqa: F811
    database: Database,  # noqa: F811
    tesla: Set,
    freezer: Any,
) -> None:
    for charged in ("101.435", "unknown", "unavailable", "101.435", "nan", "101.5"):
        tesla("battery_energy_charged", charged, **KWH)
        broker.listen()
        freezer.tick(30)
    tesla("battery_energy_discharged", "80991", unit_of_measurement="Wh")
    tesla("battery_power", "-3.3", unit_of_measurement="kW")
    tesla("home_power", "583", unit_of_measurement="W")  # not kept
    broker.listen()
    assert recorded(broker, database) == {
        "battery_energy_charged": [101.435, 101.435, 101.5],
        "battery_energy_discharged": [80.991],
        "battery_power": [-3300.0],
    }


async def test_each_pack_by_its_model(
    broker: Broker,  # noqa: F811
    database: Database,  # noqa: F811
    tesla: Set,
) -> None:
    for unit, holds in (
        ("Powerwall 3", 11.66),
        ("Expansion Pack/a", 12.8),
        ("Expansion Pack/b", 9),
    ):
        tesla("unit_pack_capacity", "14.42", unit=unit, remaining_kwh=holds, serial="secret", **KWH)
        tesla("unit_pack_temperature", "59.9", unit=unit, unit_of_measurement="°F")
    tesla("unit_pack_discharged", "56.3", unit="Powerwall 3", **KWH)
    broker.listen()
    found = recorded(broker, database)
    assert found == {
        "Powerwall 3 pack_energy": [11.66],
        "Expansion Pack pack_energy": [12.8],
        "Expansion Pack #2 pack_energy": [9],
        "Powerwall 3 pack_temperature": [pytest.approx(15.5)],
        "Expansion Pack pack_temperature": [pytest.approx(15.5)],
        "Expansion Pack #2 pack_temperature": [pytest.approx(15.5)],
        "Powerwall 3 pack_discharged": [56.3],
    }
    assert "secret" not in str(broker._known)


async def test_without_tesla_everything_else_goes_on(
    hass: HomeAssistant,
    broker: Broker,  # noqa: F811
    database: Database,  # noqa: F811
    tesla: Set,
    freezer: Any,
) -> None:
    issues = ir.async_get(hass)
    tesla("battery_power", "500", unit_of_measurement="W")
    await step(broker)
    assert issues.async_get_issue(DOMAIN, "tesla_silent") is None
    tesla("battery_power", "unavailable")
    source = broker.panel.runtime_data.coordinator.client.adapter
    freezer.tick(NOTICE_AFTER + 1)
    publish(source, "77.5")
    await step(broker)
    assert issues.async_get_issue(DOMAIN, "tesla_silent")
    assert issues.async_get_issue(DOMAIN, "not_recording") is None
    assert database.values[-1] == 77.5
    assert hass.states.get("binary_sensor.energy_broker_recording").state == "on"
    tesla("battery_power", "500", unit_of_measurement="W")
    await step(broker)
    assert issues.async_get_issue(DOMAIN, "tesla_silent") is None


async def test_no_notice_without_a_powerwall(
    hass: HomeAssistant,
    broker: Broker,  # noqa: F811
    freezer: Any,
) -> None:
    freezer.tick(NOTICE_AFTER + 1)
    await step(broker)
    assert ir.async_get(hass).async_get_issue(DOMAIN, "tesla_silent") is None


async def test_settings_when_they_change(
    broker: Broker,  # noqa: F811
    database: Database,  # noqa: F811
    tesla: Set,
) -> None:
    database.away = True
    for reserve in ("20.0", "unavailable", "20.0", "50.0"):
        tesla("backup_reserve", reserve, "number")
        tesla("operation_mode", "autonomous", "select")
        await step(broker)
    assert database.settings == []
    database.away = False
    await step(broker)
    await step(broker)
    assert sorted(database.settings) == [
        ("backup_reserve", "20.0"),
        ("backup_reserve", "50.0"),
        ("operation_mode", "autonomous"),
    ]


async def test_one_outage_from_two_sources(
    hass: HomeAssistant,
    broker: Broker,  # noqa: F811
    database: Database,  # noqa: F811
    tesla: Set,
    freezer: Any,
) -> None:
    span = grid_sensor(hass, broker)
    began = None
    for panel, powerwall in (
        ("dsm_on_grid", "on"),
        ("dsm_off_grid", "on"),  # SPAN is first to notice
        ("dsm_off_grid", "off"),
        ("dsm_on_grid", "off"),
        ("dsm_on_grid", "on"),
    ):
        hass.states.async_set(span, panel)
        tesla("grid_connected", powerwall, "binary_sensor", off_grid_run=False)
        if panel == "dsm_off_grid":
            began = began or dt_util.utcnow()
        ended = dt_util.utcnow()
        await step(broker)
        freezer.tick(20)
    found = [one for one in database.events if one.kind == OUTAGE]
    # The first word only closes what a restart left open.
    assert [(one.device, one.active) for one in found] == [
        ("House", False),
        ("House", True),
        ("House", False),
    ]
    assert (found[1].at, found[2].at, found[1].detail) == (began, ended, None)


async def test_off_grid_by_choice(
    broker: Broker,  # noqa: F811
    database: Database,  # noqa: F811
    tesla: Set,
) -> None:
    tesla("grid_connected", "off", "binary_sensor", off_grid_run=True)
    await step(broker)
    (found,) = [one for one in database.events if one.kind == OUTAGE]
    assert found.detail == "chosen: Go off-grid"


@pytest.mark.parametrize("early", [False, True])
async def test_a_battery_event_has_teslas_times(
    broker: Broker,  # noqa: F811
    database: Database,  # noqa: F811
    tesla: Set,
    freezer: Any,
    early: bool,
) -> None:
    """Tesla is asked every five minutes, so both ends are noticed late."""
    start = dt_util.utcnow().replace(microsecond=0) + timedelta(minutes=10)
    end = start + timedelta(hours=2)
    tesla("vpp_event_active", "off", "binary_sensor")
    tesla("vpp_event", start.isoformat(), end=end.isoformat())
    await step(broker)
    assert [one.active for one in database.events if one.kind == GRID_SERVICE] == [False]
    freezer.move_to(start + timedelta(minutes=4))
    tesla("vpp_event_active", "on", "binary_sensor")
    await step(broker)
    noticed = start + timedelta(minutes=40) if early else end + timedelta(minutes=4)
    freezer.move_to(noticed)
    tesla("vpp_event_active", "off", "binary_sensor")
    tesla("vpp_event", "unknown", end=None)
    await step(broker)
    found = [one for one in database.events if one.kind == GRID_SERVICE][1:]
    assert [(one.at, one.active) for one in found] == [
        (start, True),
        (noticed if early else end, False),
    ]
    assert found[0].detail == f"planned until {end.isoformat()}"


async def test_held_full_is_its_own_kind(
    hass: HomeAssistant,
    broker: Broker,  # noqa: F811
    database: Database,  # noqa: F811
    tesla: Set,
) -> None:
    start = dt_util.utcnow().replace(microsecond=0) - timedelta(minutes=3)
    tesla("backup_event", "on", "binary_sensor", kind="storm_watch", start=start.isoformat())
    await step(broker)
    (found,) = [one for one in database.events if one.kind == BATTERY_HELD]
    assert (found.at, found.device, found.detail) == (start, "Powerwall", "storm_watch")
    told = hass.states.get("event.energy_broker_power_event").attributes
    assert told["event_type"] == "battery_held_started"
