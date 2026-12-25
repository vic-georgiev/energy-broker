"""The broker inside Home Assistant, over a replayed panel and a database that comes and goes."""

from __future__ import annotations

import sys
import time
from collections.abc import Iterator
from datetime import date, datetime
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import asyncpg
import pytest
from homeassistant.config_entries import SOURCE_USER, ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir
from homeassistant.util import dt as dt_util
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
from custom_components.energy_broker.events import OUTAGE, OVERLOAD, PANEL_SILENT, Event
from custom_components.energy_broker.rates import Plan
from custom_components.energy_broker.store import Store

from .panel import adapter, publish, runtime

SETTINGS = {"host": "nas", "database": "energy", "user": "energy", "password": "test"}


class Database:
    """What reached the database, and whether it is there."""

    def __init__(self) -> None:
        self.away = False
        self.values: list[float] = []
        self.events: list[Event] = []
        self.settings: list[tuple[str, str]] = []
        self.kept = (Plan(date(2000, 1, 1), "time_of_day", "assumed"),)

    async def add(self, _known: Any, batch: Any) -> None:
        if self.away:
            raise ConnectionRefusedError
        self.values += batch.value

    async def add_event(self, event: Event) -> None:
        if self.away:
            raise ConnectionRefusedError
        self.events.append(event)

    async def add_setting(self, _at: datetime, _source: str, name: str, value: str) -> None:
        if self.away:
            raise ConnectionRefusedError
        self.settings.append((name, value))

    async def plans(self, *_: Any) -> tuple[Plan, ...]:
        if self.away:
            raise ConnectionRefusedError
        return self.kept

    async def add_plan(self, _utility: str, plan: Plan) -> None:
        if self.away:
            raise ConnectionRefusedError
        self.kept = (*self.kept, plan)


@pytest.fixture
def database() -> Iterator[Database]:
    found = Database()
    with (
        patch.object(Store, "add_readings", side_effect=found.add),
        patch.object(Store, "add_event", side_effect=found.add_event),
        patch.object(Store, "add_setting", side_effect=found.add_setting),
        patch.object(Store, "plans", side_effect=found.plans),
        patch.object(Store, "add_plan", side_effect=found.add_plan),
        patch.object(Store, "set_prices", return_value=0),
        patch.object(Store, "set_used_prices", return_value=0),
        patch.object(Store, "condense", return_value=0),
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
    broker.watch()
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
        patch.object(broker, "condense") as condense,
        pytest.raises(InterruptedError),
    ):
        await broker.record()
    # At the start, 00:03 and 01:03; and on the Green's disk each minute.
    assert write.call_count == condense.call_count == 3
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


async def test_a_renamed_circuit_keeps_its_sensor(
    hass: HomeAssistant, broker: Broker, freezer: Any, caplog: pytest.LogCaptureFixture
) -> None:
    """The SPAN integration builds a new adapter when a name changes in the SPAN app."""

    async def minute(source: Any, value: str) -> dict[str, Any]:
        publish(source, value)
        for _ in range(2):
            freezer.tick(60)
            publish(source, value)
            await step(broker)
        return {one.entity_id: one for one in hass.states.async_all("sensor")}

    client = broker.panel.runtime_data.coordinator.client
    before = await minute(client.adapter, "-150")
    (sensor,) = [one for one, state in before.items() if state.state == "150"]
    for name, watts in (("New name", "160"), ("Newer name", "170"), ("New name", "180")):
        client.adapter = adapter()
        circuit = next(
            one
            for one in client.adapter._children()
            if one.description["type"].endswith(".circuit") and one.get_property("info", "spaces")
        )
        client.adapter.handle_message(f"ebus/5/{circuit.device_id}/info/name", name)
        after = await minute(client.adapter, f"-{watts}")
        assert after.keys() == before.keys()
        assert after[sensor].state == watts
        assert after[sensor].name.endswith(name)
    assert "unique IDs" not in caplog.text


def grid_sensor(hass: HomeAssistant, broker: Broker) -> str:
    """The SPAN integration's sensor that tells whether the panel is on the grid."""
    return (
        er.async_get(hass)
        .async_get_or_create(
            "sensor",
            "span_panel",
            "grid",
            config_entry=broker.panel,
            translation_key="dsm_grid_state",
        )
        .entity_id
    )


async def test_an_outage_is_kept_and_told_once(
    hass: HomeAssistant, broker: Broker, database: Database
) -> None:
    sensor = grid_sensor(hass, broker)
    hass.states.async_set(sensor, "dsm_on_grid")
    await step(broker)
    # Nothing was wrong, so nothing is told; the database closes what a restart left open.
    assert {(one.kind, one.active) for one in database.events} == {
        (OUTAGE, False),
        (PANEL_SILENT, False),
    }
    assert hass.states.get("event.energy_broker_power_event").state == "unknown"
    database.events.clear()
    for state in ("dsm_off_grid", "unavailable", "dsm_off_grid", "dsm_on_grid"):
        hass.states.async_set(sensor, state)
        await step(broker)
    assert [(one.kind, one.device, one.active) for one in database.events] == [
        (OUTAGE, "House", True),
        (OUTAGE, "House", False),
    ]
    told = hass.states.get("event.energy_broker_power_event").attributes
    assert (told["event_type"], told["device"]) == ("outage_ended", "House")


async def test_events_wait_for_the_nas_through_a_restart(
    hass: HomeAssistant, broker: Broker, database: Database
) -> None:
    await step(broker)
    database.events.clear()
    database.away = True
    alert = {
        "alert_name": "Pool",
        "alert_type": "spike",
        "current_a": 41.2,
        "utilization_pct": 103,
        "monitoring_rating_a": 40,
    }
    hass.bus.async_fire("span_panel_current_alert", alert | {"test": True})
    hass.bus.async_fire("span_panel_current_alert", alert)
    await step(broker)
    assert database.events == []
    after = Broker(hass, broker.config_entry, Store(SETTINGS))
    await after.restore_events()
    database.away = False
    await after.write()
    ((at, *rest),) = database.events
    assert rest == [OVERLOAD, "Pool", None, "spike: 41.2 A, 103% of 40 A"]
    assert abs(at.timestamp() - time.time()) < 60
    again = Broker(hass, broker.config_entry, Store(SETTINGS))
    await again.restore_events()
    assert again._events == []
    await broker.write()


async def open_settings(hass: HomeAssistant, broker: Broker, step: str) -> Any:
    form = await hass.config_entries.options.async_init(broker.config_entry.entry_id)
    return await hass.config_entries.options.async_configure(
        form["flow_id"], {"next_step_id": step}
    )


async def test_settings_form(hass: HomeAssistant, broker: Broker) -> None:
    entry = broker.config_entry
    form = await open_settings(hass, broker, "storage")
    chosen = {"reading_days": 365.0, "event_minutes": 5.0, "minute_days": 30.0}
    form = await hass.config_entries.options.async_configure(form["flow_id"], chosen)
    assert form["errors"] == {"minute_days": "minutes_needed"}
    form = await hass.config_entries.options.async_configure(
        form["flow_id"], chosen | {"minute_days": 0.0}
    )
    assert form["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()
    assert entry.runtime_data is not broker
    assert entry.runtime_data.settings == {
        "reading_days": 365,
        "event_minutes": 5,
        "minute_days": 0,
    }


async def test_a_bill_confirms_a_plan(
    hass: HomeAssistant, broker: Broker, database: Database
) -> None:
    await step(broker)
    form = await open_settings(hass, broker, "bill")

    async def enter(since: str) -> Any:
        return await hass.config_entries.options.async_configure(
            form["flow_id"], {"plan": "low_use", "since": since}
        )

    assert (await enter("2099-01-01"))["errors"] == {"since": "future"}
    database.away = True
    assert (await enter("2026-10-30"))["errors"] == {"base": "cannot_connect"}
    database.away = False
    assert (await enter("2026-10-30"))["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()
    assert broker.config_entry.runtime_data is broker  # nothing to reload for
    assert broker.plans == database.kept
    assert database.kept[-1] == Plan(date(2026, 10, 30), "low_use", "bill")


class Utility:
    """The Opower integration's connection, for an electric and a gas account."""

    def __init__(self, *codes: tuple[int, str | None]) -> None:
        self.codes = codes
        self.listeners: list[Any] = []
        self.api = SimpleNamespace(
            utility=SimpleNamespace(subdomain=lambda: "smud"),
            async_get_accounts=self.accounts,
            async_get_cost_reads=self.reads,
        )

    def async_add_listener(self, listener: Any) -> Any:
        self.listeners.append(listener)
        return lambda: self.listeners.remove(listener)

    async def accounts(self) -> list[Any]:
        return [SimpleNamespace(meter_type=SimpleNamespace(name=one)) for one in ("GAS", "ELEC")]

    async def reads(self, account: Any, *_: Any) -> list[Any]:
        assert account.meter_type.name == "ELEC"
        return [
            SimpleNamespace(
                start_time=datetime(2026, 12, day, 12, tzinfo=dt_util.UTC),
                read_components=[SimpleNamespace(day_part=part)],
            )
            for day, part in self.codes
        ]


@pytest.mark.parametrize(
    ("codes", "added", "notice"),
    [
        ([(1, "ON_PEAK+RT02/TOD")], Plan(date(2026, 12, 1), "time_of_day", "utility"), False),
        (
            [(1, "OFF_PEAK+RT02/TOD"), (2, "OFF_PEAK+RTL1/TOD"), (3, "ON_PEAK+RTL1/TOD")],
            Plan(date(2026, 12, 2), "low_use", "utility"),
            False,
        ),
        ([(1, "ON_PEAK+RTL1/TOD")], None, True),  # another plan, but since when?
        ([(1, "ON_PEAK+RT02/TOD"), (2, "ON_PEAK+RT99/TOD")], None, True),
        ([(1, None), (2, "ON_PEAK")], None, False),
    ],
)
async def test_the_utility_confirms_the_plan(
    hass: HomeAssistant,
    broker: Broker,
    database: Database,
    monkeypatch: pytest.MonkeyPatch,
    codes: list[tuple[int, str | None]],
    added: Plan | None,
    notice: bool,
) -> None:
    monkeypatch.setitem(
        sys.modules, "opower", SimpleNamespace(AggregateType=SimpleNamespace(DAY="day"))
    )
    await step(broker)
    before = database.kept
    utility = Utility(*codes)
    entry = MockConfigEntry(domain="opower", state=ConfigEntryState.LOADED)
    entry.add_to_hass(hass)
    entry.runtime_data = utility
    broker.follow_utility()
    broker.follow_utility()
    assert len(utility.listeners) == 1
    await hass.async_block_till_done(wait_background_tasks=False)
    await broker.check_plan()
    assert database.kept == before + ((added,) if added else ())
    assert bool(ir.async_get(hass).async_get_issue(DOMAIN, "plan_unclear")) is notice
    await broker.stop()
    assert not utility.listeners
    entry.mock_state(hass, ConfigEntryState.NOT_LOADED)


async def test_price_sensors(hass: HomeAssistant, broker: Broker, freezer: Any) -> None:
    await hass.config.async_set_time_zone("America/Los_Angeles")
    freezer.move_to("2026-12-23 01:30:00+00:00")
    await step(broker)
    plan = hass.states.get("sensor.energy_broker_rate_plan")
    assert (plan.state, plan.attributes["confirmed"]) == ("time_of_day", "assumed")
    assert hass.states.get("sensor.energy_broker_rate_period").state == "peak"
    assert hass.states.get("sensor.energy_broker_electricity_price").state == "0.1776"
    assert hass.states.get("sensor.energy_broker_export_price").state == "0.096"
    assert (
        hass.states.get("sensor.energy_broker_next_price_change").state
        == "2026-12-23T04:00:00+00:00"
    )


async def test_nothing_is_cleared_while_an_event_waits(broker: Broker, database: Database) -> None:
    await step(broker)
    with patch.object(Store, "tidy", return_value=0) as tidy:
        broker._events.append(database.events[0])
        await broker._tidy()
        tidy.assert_not_called()
        broker._events.clear()
        await broker._tidy()
    readings, around, minutes = tidy.call_args.args
    assert (readings.days, around.seconds, minutes) == (7, 600, None)


async def test_a_notice_when_readings_cannot_be_deleted(
    hass: HomeAssistant, broker: Broker, database: Database
) -> None:
    await step(broker)
    issues = ir.async_get(hass)
    with patch.object(Store, "tidy", side_effect=(12, 0)):
        await broker._tidy()
        found = issues.async_get_issue(DOMAIN, "minutes_missing")
        assert found and found.translation_placeholders == {"minutes": "12"}
        await broker._tidy()
    assert issues.async_get_issue(DOMAIN, "minutes_missing") is None


async def test_condenses_from_the_oldest_reading_written(broker: Broker) -> None:
    source = broker.panel.runtime_data.coordinator.client.adapter
    await step(broker)
    publish(source, "7.5")
    first = broker.buffer.oldest().at[0]
    broker._oldest = None
    await broker.write()
    with patch.object(Store, "condense", side_effect=(ConnectionRefusedError, 3, 0)) as condense:
        await broker.condense()
        publish(source, "8.5")
        await broker.write()
        await broker.condense()
        await broker.condense()
    oldest = [call.args[1] for call in condense.call_args_list]
    at = pytest.approx(first, abs=1e-3)
    assert [one and one.timestamp() for one in oldest] == [at, at, None]
