"""The broker inside Home Assistant, over a replayed panel and a database that comes and goes."""

from __future__ import annotations

import time
from collections.abc import Iterator
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import asyncpg
import pytest
from homeassistant.config_entries import SOURCE_USER, ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import issue_registry as ir
from pytest_homeassistant.common import MockConfigEntry

from custom_components.energy_broker import (
    DOMAIN,
    HOUR,
    MINUTE,
    NOTICE_AFTER,
    SILENT_AFTER,
    Broker,
    journal_path,
    next_write,
)
from custom_components.energy_broker.store import Store

from .panel import adapter, publish, runtime

SETTINGS = {"host": "nas", "database": "energy", "user": "energy", "password": "test"}


class Database:
    """What reached the database, and whether it is there."""

    def __init__(self) -> None:
        self.away = False
        self.values: list[float] = []

    async def add(self, _known: Any, batch: Any) -> None:
        if self.away:
            raise ConnectionRefusedError
        self.values += batch.value


@pytest.fixture
def database() -> Iterator[Database]:
    found = Database()
    with (
        patch.object(Store, "add_readings", side_effect=found.add),
        patch.object(Broker, "keep_synced"),
    ):
        yield found


@pytest.fixture(autouse=True)
def config_folder(hass: HomeAssistant, tmp_path: Any) -> None:
    hass.config.config_dir = str(tmp_path)
    (tmp_path / ".storage").mkdir()


@pytest.fixture
async def broker(hass: HomeAssistant, database: Database) -> Broker:
    """The broker, set up beside one loaded panel."""
    panel = MockConfigEntry(domain="span_panel", title="MAIN 40", state=ConfigEntryState.LOADED)
    panel.add_to_hass(hass)
    panel.runtime_data = runtime(adapter())
    entry = MockConfigEntry(domain=DOMAIN, data=SETTINGS)
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    entry.runtime_data.panel = panel
    return entry.runtime_data


async def step(broker: Broker) -> None:
    broker.listen()
    await broker.write()
    broker.report()
    await broker.hass.async_block_till_done()


async def test_records_and_says_so(hass: HomeAssistant, broker: Broker, database: Database) -> None:
    await step(broker)
    assert len(database.values) > 50
    assert hass.states.get("binary_sensor.energy_broker_recording").state == "on"
    assert hass.states.get("sensor.energy_broker_readings_waiting").state == "0"


async def test_keeps_readings_while_the_nas_is_away(
    hass: HomeAssistant, broker: Broker, database: Database
) -> None:
    await step(broker)
    database.values.clear()
    database.away = True
    source = broker.panel.runtime_data.coordinator.client.adapter
    for value in range(10):
        publish(source, f"{value}.5")
        await step(broker)
    assert hass.states.get("binary_sensor.energy_broker_recording").state == "off"
    assert hass.states.get("sensor.energy_broker_readings_waiting").state == "10"
    database.away = False
    await step(broker)
    assert database.values == [value + 0.5 for value in range(10)]
    assert hass.states.get("binary_sensor.energy_broker_recording").state == "on"


async def test_notice_when_a_panel_falls_silent(
    hass: HomeAssistant, broker: Broker, freezer: Any
) -> None:
    await step(broker)
    freezer.tick(SILENT_AFTER + 1)
    await step(broker)
    assert broker.data.silent == ("MAIN 40",)
    issues = ir.async_get(hass)
    assert issues.async_get_issue(DOMAIN, "not_recording") is None
    freezer.tick(NOTICE_AFTER)
    await step(broker)
    assert issues.async_get_issue(DOMAIN, "not_recording")
    publish(broker.panel.runtime_data.coordinator.client.adapter, "7.25")
    await step(broker)
    assert issues.async_get_issue(DOMAIN, "not_recording") is None


async def test_unloading_writes_what_is_left(
    hass: HomeAssistant, broker: Broker, database: Database
) -> None:
    await step(broker)
    database.values.clear()
    source = broker.panel.runtime_data.coordinator.client.adapter
    publish(source, "42.5")
    assert await hass.config_entries.async_unload(broker.config_entry.entry_id)
    publish(source, "43.5")
    assert database.values == [42.5]


@pytest.mark.parametrize(
    ("raised", "problem"),
    [(asyncpg.InvalidPasswordError("no"), "invalid_auth"), (TimeoutError(), "cannot_connect")],
)
async def test_set_up_names_the_problem(
    hass: HomeAssistant, database: Database, raised: Exception, problem: str
) -> None:
    form = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
    with patch.object(Store, "open", side_effect=raised):
        form = await hass.config_entries.flow.async_configure(form["flow_id"], SETTINGS)
    assert form["errors"] == {"base": problem}
    with patch.object(Store, "open"):
        form = await hass.config_entries.flow.async_configure(form["flow_id"], SETTINGS)
    assert form["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()


def test_writes_once_an_hour_just_after_it() -> None:
    hour = 1_797_980_400
    assert next_write(hour) == hour + 180
    assert next_write(hour + 180) == hour + HOUR + 180
    assert next_write(hour + 1000) == hour + HOUR + 180


async def test_the_loop_waits_for_the_hour(
    hass: HomeAssistant, broker: Broker, database: Database, freezer: Any
) -> None:
    freezer.move_to("2026-12-22 23:10:00")
    # The broker that was set up has a loop of its own; run one by hand instead.
    panel = broker.panel
    assert await hass.config_entries.async_unload(broker.config_entry.entry_id)
    broker = Broker(hass, broker.config_entry, Store(SETTINGS))
    waits: list[float] = []

    async def sleep(seconds: float) -> None:
        waits.append(seconds)
        freezer.tick(seconds)
        publish(panel.runtime_data.coordinator.client.adapter, f"{len(waits)}.5")
        if len(waits) == 2 * HOUR / 5:
            raise InterruptedError

    with (
        patch("custom_components.energy_broker.asyncio", SimpleNamespace(sleep=sleep)),
        patch.object(broker, "write", wraps=broker.write) as write,
        patch.object(broker, "save", wraps=broker.save) as save,
        pytest.raises(InterruptedError),
    ):
        await broker.record()
    # At the start, 00:03 and 01:03; and on the Green's disk each minute.
    assert write.call_count == 3
    assert save.call_count == 2 * HOUR / MINUTE


async def test_a_power_cut_loses_nothing_saved(
    hass: HomeAssistant, broker: Broker, database: Database
) -> None:
    await step(broker)
    source = broker.panel.runtime_data.coordinator.client.adapter
    database.values.clear()
    for value in range(3):
        publish(source, f"{value}.25")
        await broker.save()
    with journal_path(hass).open("ab") as file:
        file.write(b'{"series": [], "count": 9}\nbroken off')
    after = Broker(hass, broker.config_entry, Store(SETTINGS))
    after.restore()
    assert len(after.buffer) == 3
    # It goes on in the same file, also with series it had not met.
    after.listen()
    await after.save()
    again = Broker(hass, broker.config_entry, Store(SETTINGS))
    again.restore()
    assert list(again._known) == list(after._known)
    assert len(again.buffer) == len(after.buffer)
    await again.write()
    assert database.values[:3] == [0.25, 1.25, 2.25]
    assert not journal_path(hass).exists()
    await broker.write()


async def test_a_full_disk_does_not_stop_recording(broker: Broker, database: Database) -> None:
    await step(broker)
    database.values.clear()
    publish(broker.panel.runtime_data.coordinator.client.adapter, "5.5")
    with patch.object(broker._journal, "append", side_effect=OSError("full")):
        await broker.save()
    await broker.write()
    assert database.values == [5.5]


async def test_power_by_the_minute(hass: HomeAssistant, broker: Broker, freezer: Any) -> None:
    source = broker.panel.runtime_data.coordinator.client.adapter
    freezer.move_to("2026-12-22 23:20:00")
    broker._minute = time.time()
    publish(source, "-100")
    broker._means.take(time.time())
    freezer.tick(45)
    publish(source, "-300")
    freezer.tick(15)
    await step(broker)
    circuits = [
        one
        for one in hass.states.async_all("sensor")
        if one.attributes.get("device_class") == "power"
    ]
    assert len(circuits) > 5
    assert "150" in {one.state for one in circuits}
    freezer.tick(SILENT_AFTER + 1)
    await step(broker)
    assert {hass.states.get(one.entity_id).state for one in circuits} == {"unavailable"}
