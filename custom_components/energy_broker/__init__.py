"""One broker for the house's energy data: live readings and metered energy to the NAS."""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from functools import partial
from pathlib import Path
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EVENT_HOMEASSISTANT_STOP, Platform
from homeassistant.core import CALLBACK_TYPE, Event, HomeAssistant, callback
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.storage import Store as Saved
from homeassistant.helpers.sun import is_up
from homeassistant.helpers.typing import ConfigType
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator
from homeassistant.util import dt as dt_util

from . import costs, events, plans, power, rates, span_cloud, statistics, tesla, utility
from .buffer import Batch, Buffer
from .journal import Journal
from .span_local import PanelTap, coordinator, panel_entries
from .store import UNAVAILABLE, Series, Store

_LOGGER = logging.getLogger(__name__)

DOMAIN = "energy_broker"
CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)
PLATFORMS = (Platform.BINARY_SENSOR, Platform.EVENT, Platform.SENSOR)

# A day at the 35 readings a second measured on both panels: 55 MB, and only while the
# NAS is away.
BUFFER_LIMIT = 3_100_000
BYTES_EACH = 18
LISTEN_EVERY = 5
MINUTE = 60
HOUR = 3600
# Everything goes to the NAS together once an hour, when SPAN has the hour's last minute.
PAST_THE_HOUR = 180
RETRY_SYNC = 600
# Each hour looks two hours back for late minutes; every sixth, a day back.
OVERLAP = timedelta(hours=2)
LONG_OVERLAP = timedelta(days=1)
LONG_EVERY = 6
# Main power changes every second or two, so a panel this quiet has stopped.
SILENT_AFTER = 60
NOTICE_AFTER = 600
# SPAN and SMUD agree within 0.6% over any week so far.
DISAGREE = 2.0

# The settings, with what holds until they are changed.
# Before 0.5 the plan was a setting; what was chosen is where the record of plans begins.
PLAN = "plan"
SMUD = "SMUD"
READING_DAYS = "reading_days"
EVENT_MINUTES = "event_minutes"
MINUTE_DAYS = "minute_days"
DEFAULTS: Mapping[str, Any] = {
    READING_DAYS: 7,
    EVENT_MINUTES: 10,
    MINUTE_DAYS: 0,
}


def next_write(now: float) -> float:
    """Return when the hour's data goes to the NAS next."""
    return ((now - PAST_THE_HOUR) // HOUR + 1) * HOUR + PAST_THE_HOUR


def journal_path(hass: HomeAssistant) -> Path:
    """Return where the waiting readings are kept."""
    return Path(hass.config.path(".storage", f"{DOMAIN}.readings"))


type BrokerConfigEntry = ConfigEntry[Broker]


@dataclass(frozen=True)
class Status:
    """How the broker is doing."""

    nas: bool = False
    silent: tuple[str, ...] = ()
    waiting: int = 0
    lost: int = 0
    synced: datetime | None = None
    power: Mapping[Series, int] = field(default_factory=dict)
    plan: rates.Plan | None = None
    rate: rates.Rate | None = None
    rate_until: datetime | None = None
    difference: float | None = None

    @property
    def recording(self) -> bool:
        """Whether every panel's readings reach the NAS."""
        return self.nas and not self.silent


class Broker(DataUpdateCoordinator[Status]):
    """Takes in the readings, writes them, and fills the record from the clouds."""

    def __init__(self, hass: HomeAssistant, entry: BrokerConfigEntry, store: Store) -> None:
        """Start with nothing."""
        super().__init__(hass, _LOGGER, config_entry=entry, name=DOMAIN, always_update=False)
        self.data = Status()
        self.store = store
        self.buffer = Buffer(BUFFER_LIMIT)
        self._journal = Journal(journal_path(hass), BUFFER_LIMIT * BYTES_EACH)
        self._unsaved = Batch()
        self._means = power.Means()
        self._averaged: dict[int, Series] = {}
        self._power: dict[Series, int] = {}
        self._heard: dict[str, float] = {}
        self._known: dict[Series, int] = {}
        self._taps: dict[str, PanelTap] = {}
        self._tesla = tesla.TeslaTap(self._number, self.add)
        self._started = time.time()
        self._writing = asyncio.Lock()
        self._nas = False
        self._oldest: float | None = None
        self._write_at = 0.0
        self._minute = 0.0
        self._synced: datetime | None = None
        self._good = time.time()
        self._difference: float | None = None
        self.settings = {**DEFAULTS, **entry.options}
        self.plans: tuple[rates.Plan, ...] = ()
        self._utility: Any = None
        self._leave_utility: CALLBACK_TYPE | None = None
        self._events: list[events.Event] = []
        self._signs = events.Signs()
        self._settings: list[tesla.Setting] = []
        self._set: dict[str, str] = {}
        self._active: dict[tuple[str, str], bool] = {}
        self._on_event: list[Callable[[events.Event], None]] = []
        self._saved_events: Saved[list[list[Any]]] = Saved(hass, 1, f"{DOMAIN}.events")

    def _number(self, series: Series) -> int:
        number = self._known.setdefault(series, len(self._known))
        if power.wanted(series) and number not in self._averaged:
            # A circuit renamed in the SPAN app goes on under its new name only.
            for old in [n for n, one in self._averaged.items() if one[:3] == series[:3]]:
                del self._averaged[old]
                self._means.forget(old)
            self._averaged[number] = series
        return number

    def restore(self) -> None:
        """Take back what waited when Home Assistant last stopped."""
        self._journal.restore(self._number, self.buffer.add)

    def add(self, series: int, at: float, value: float) -> None:
        """Take one reading."""
        self.buffer.add(series, at, value)
        self._unsaved.series.append(series)
        self._unsaved.at.append(at)
        self._unsaved.value.append(value)
        if series in self._averaged:
            self._means.add(series, at, value)
            self._heard[self._averaged[series].device] = at

    def listen(self) -> None:
        """Follow every panel's current connection."""
        entries = {entry.entry_id: entry for entry in panel_entries(self.hass)}
        for gone in self._taps.keys() - entries.keys():
            self._taps.pop(gone).stop()
        for entry_id, entry in entries.items():
            tap = self._taps.setdefault(entry_id, PanelTap(self._number, self.add))
            source = coordinator(entry)
            tap.watch(getattr(source.client, "adapter", None) if source else None)
        self._tesla.read(self.hass)

    @callback
    def on_event(self, listener: Callable[[events.Event], None]) -> CALLBACK_TYPE:
        """Call this for every event; return how to stop."""
        self._on_event.append(listener)
        return partial(self._on_event.remove, listener)

    @callback
    def happened(self, event: events.Event) -> None:
        """Take an event, unless it only repeats what is known."""
        if event.active is not None:
            key = (event.kind, event.device)
            before = self._active.get(key)
            if before is event.active:
                return
            self._active[key] = event.active
        self._events.append(event)
        # The first word that nothing is wrong only closes what was open before a restart.
        if event.active is not False or before:
            for listener in self._on_event:
                listener(event)

    @callback
    def overloaded(self, event: Event) -> None:
        """Take an alert of the SPAN integration."""
        if found := events.overload(event.data):
            self.happened(found)

    def watch(self) -> None:
        """Look for events and changed settings."""
        for event in self._signs.seen(self.hass):
            self.happened(event)
        for setting in tesla.settings(self.hass):
            if self._set.get(setting.name) != setting.value:
                self._set[setting.name] = setting.value
                self._settings.append(setting)
        now = time.time()
        titles = {entry.entry_id: entry.title for entry in panel_entries(self.hass)}
        for entry_id, tap in self._taps.items():
            if tap.last:
                silent = now - tap.last > SILENT_AFTER
                since = dt_util.utc_from_timestamp(tap.last if silent else now)
                self.happened(events.Event(since, events.PANEL_SILENT, titles[entry_id], silent))

    async def restore_events(self) -> None:
        """Take back the events the NAS did not get."""
        for at, *rest in await self._saved_events.async_load() or []:
            if when := dt_util.parse_datetime(str(at)):
                self._events.append(events.Event(when, *rest))

    async def _write_events(self) -> None:
        """Send the events, each once. Readings may be cleared only after."""
        while self._events:
            await self.store.add_event(self._events[0])
            self._events.pop(0)
        await self._saved_events.async_save([])

    async def save(self) -> None:
        """Put the readings since the last time on Home Assistant's disk."""
        async with self._writing:
            batch, self._unsaved = self._unsaved, Batch()
            if not batch.series:
                return
            try:
                await self.hass.async_add_executor_job(
                    self._journal.append, list(self._known), batch
                )
            except OSError as err:
                _LOGGER.warning("The waiting readings are in memory only: %s", err)

    async def write(self) -> None:
        """Send what waits to the NAS, oldest first, until none is left or it fails."""
        async with self._writing:
            known = list(self._known)
            try:
                while (batch := self.buffer.oldest()) is not None:
                    await self.store.add_readings(known, batch)
                    self._oldest = min(self._oldest or batch.at[0], batch.at[0])
                    self.buffer.written(batch)
                    known = list(self._known)
                self._unsaved = Batch()
                if self._events:
                    await self._write_events()
                while self._settings:
                    await self.store.add_setting(*self._settings[0])
                    self._settings.pop(0)
                if not self.plans:
                    await self._load_plans()
                self._nas = True
                await self.hass.async_add_executor_job(self._journal.clear)
            except UNAVAILABLE as err:
                if self._nas:
                    _LOGGER.warning("The NAS does not take readings; keeping them: %s", err)
                self._nas = False
                await self._saved_events.async_save([list(one) for one in self._events])

    async def condense(self) -> None:
        """Condense what was written. If it fails, the next run takes it along."""
        oldest = self._oldest
        try:
            changed = await self.store.condense(
                dt_util.utcnow(), dt_util.utc_from_timestamp(oldest) if oldest else None
            )
        except UNAVAILABLE as err:
            _LOGGER.warning("The readings were not condensed, trying again next hour: %s", err)
            return
        self._oldest = None
        _LOGGER.debug("Condensed minutes: %d new or revised", changed)

    def report(self) -> None:
        """Publish the state, and raise a notice when recording has stopped for a while."""
        now = time.time()
        if now - self._minute >= MINUTE:
            self._minute = now // MINUTE * MINUTE
            means = {
                self._averaged[one]: mean
                for one, mean in self._means.take(now).items()
                if now - self._heard[self._averaged[one].device] <= SILENT_AFTER
            }
            self._power = power.house(means, is_up(self.hass))
        titles = {entry.entry_id: entry.title for entry in panel_entries(self.hass)}
        silent = tuple(
            titles[entry_id]
            for entry_id, tap in self._taps.items()
            if now - tap.last > SILENT_AFTER
        )
        hour = dt_util.utc_from_timestamp(now // HOUR * HOUR)
        status = Status(
            self._nas,
            silent,
            0 if self._nas else len(self.buffer),
            self.buffer.lost,
            self._synced,
            self._power,
            rates.plan_on(self.plans, dt_util.as_local(hour).date()) if self.plans else None,
            rates.rate(self.plans, hour) if self.plans else None,
            rates.next_change(self.plans, hour) if self.plans else None,
            self._difference,
        )
        self.async_set_updated_data(status)
        if status.recording:
            self._good = now
        self._notice(
            "not_recording",
            now - self._good > NOTICE_AFTER,
            what=", ".join((*(() if self._nas else ("NAS",)), *silent)),
        )

        # The panels go on without Tesla, so it has a notice of its own.
        self._notice(
            "tesla_silent",
            bool(tesla.entries(self.hass))
            and now - max(self._tesla.last, self._started) > NOTICE_AFTER,
        )
        self._notice("prices_out_of_date", dt_util.as_local(hour).date() > rates.KNOWN_UNTIL)

    def _notice(self, name: str, wrong: bool, **details: str) -> None:
        """Raise a notice, or take it back."""
        if not wrong:
            ir.async_delete_issue(self.hass, DOMAIN, name)
            return
        ir.async_create_issue(
            self.hass,
            DOMAIN,
            name,
            is_fixable=False,
            severity=ir.IssueSeverity.WARNING,
            translation_key=name,
            translation_placeholders=details,
        )

    async def record(self) -> None:
        """Listen, keep and write, for as long as Home Assistant runs."""
        saved = 0.0
        while True:
            self.listen()
            self.watch()
            now = time.time()
            # An event or a changed setting does not wait for the hour.
            if now >= self._write_at or (self._nas and (self._events or self._settings)):
                hourly = now >= self._write_at
                await self.write()
                self._write_at = next_write(now) if self._nas else now + MINUTE
                if hourly and self._nas:
                    await self.condense()
            if now - saved >= MINUTE:
                await self.save()
                saved = now
            self.report()
            await asyncio.sleep(LISTEN_EVERY)

    async def sync(self, *, long: bool = True) -> bool:
        """Copy the metered energy and bring the hours up to date; whether all of it worked."""

        async def attempt(name: str, job: Callable[[], Awaitable[int]]) -> bool:
            try:
                changed = await job()
            except Exception as err:  # noqa: BLE001 - any source may fail; the others go on
                _LOGGER.warning("%s not copied, trying again later: %s", name, err)
                return False
            _LOGGER.debug("%s: %d rows new or revised", name, changed)
            return True

        done = [
            await attempt(
                f"{entry.title} history",
                partial(
                    span_cloud.sync,
                    self.hass,
                    entry,
                    self.store,
                    LONG_OVERLAP if long else OVERLAP,
                ),
            )
            for entry in panel_entries(self.hass)
        ]
        if long:
            done.append(
                await attempt("Utility meters", partial(utility.sync, self.hass, self.store))
            )
        done.append(await attempt("Hourly energy", self.store.refresh_hours))
        done.append(
            await attempt(
                "Prices",
                partial(
                    self._price,
                    None if long else dt_util.utcnow().replace(minute=0, second=0, microsecond=0),
                ),
            )
        )
        done.append(await attempt("Statistics", partial(statistics.sync, self.hass, self.store)))
        if long:
            self.follow_utility()
            done.append(await attempt("The comparison with SMUD", self._compare))
            done.append(await attempt("Old readings", self._tidy))
        if all(done):
            self._synced = dt_util.utcnow()
        return all(done)

    async def _load_plans(self) -> None:
        self.plans = await self.store.plans(SMUD, self.settings.get(PLAN, rates.DEFAULT_PLAN))

    async def _price(self, since: datetime | None) -> int:
        await self._load_plans()
        changed = await self.store.set_prices(partial(rates.rate, self.plans), since)
        return changed + await self.store.set_used_prices(since and since - timedelta(days=2))

    async def change_plan(self, plan: rates.Plan) -> None:
        """Record a plan the utility or a bill confirms, and price the hours since then anew."""
        await self.store.add_plan(SMUD, plan)
        await self._price(None)
        self._notice("plan_unclear", False)

    def follow_utility(self) -> None:
        """Check the plan now and after each update of the Opower integration."""

        @callback
        def check() -> None:
            if self.config_entry:
                self.config_entry.async_create_background_task(
                    self.hass, self.check_plan(), "energy_broker rate plan"
                )

        try:
            found = plans.connection(self.hass)
        except AttributeError as err:
            _LOGGER.warning("The rate plan cannot be checked with SMUD: %r", err)
            return
        if found is None or found is self._utility:
            return
        if self._leave_utility:
            self._leave_utility()
        self._utility = found
        self._leave_utility = found.async_add_listener(check)
        check()

    async def check_plan(self) -> None:
        """Bring the record of plans in line with what the utility reports."""
        try:
            codes = await plans.reported(self._utility)
            _LOGGER.debug("SMUD names a plan for %d days: %s", len(codes), codes[-1:])
            verdict = plans.judge(self.plans, codes)
            if verdict.plan:
                await self.change_plan(verdict.plan)
            if codes:
                self._notice("plan_unclear", bool(verdict.unclear), code=verdict.unclear or "")
        except Exception as err:  # noqa: BLE001 - another integration's connection; asked again later
            _LOGGER.warning("The rate plan was not checked with SMUD: %r", err)

    async def _compare(self) -> int:
        self._difference = await self.store.difference()
        self._notice(
            "meters_disagree",
            abs(self._difference or 0) > DISAGREE,
            percent=f"{self._difference or 0:.1f}",
        )
        return 0

    async def _tidy(self) -> int:
        # The readings around an event can only be kept once the NAS knows of it.
        if self._events:
            return 0
        minutes = self.settings[MINUTE_DAYS]
        missing = await self.store.tidy(
            timedelta(days=self.settings[READING_DAYS]),
            timedelta(minutes=self.settings[EVENT_MINUTES]),
            timedelta(days=minutes) if minutes else None,
        )
        self._notice("minutes_missing", bool(missing), minutes=str(missing))
        return 0

    async def keep_synced(self) -> None:
        """Copy the metered energy every hour, just after the readings."""
        # The panels' first readings show that the SPAN integration is ready.
        while not self._nas or not all(tap.last for tap in self._taps.values()):
            await asyncio.sleep(LISTEN_EVERY)
        long = True
        while True:
            done = await self.sync(long=long)
            now = time.time()
            await asyncio.sleep(next_write(now) + MINUTE - now if done else RETRY_SYNC)
            long = not done or time.time() // HOUR % LONG_EVERY == 0

    async def stop(self, _event: Event | None = None) -> None:
        """Stop listening and write what is left."""
        if self._leave_utility:
            self._leave_utility()
            self._leave_utility = None
        for tap in self._taps.values():
            tap.stop()
        await self.save()
        await self.write()
        await self.store.close()


async def async_setup(hass: HomeAssistant, _config: ConfigType) -> bool:
    """Offer the costs to the dashboards."""
    await costs.register(hass)
    return True


async def async_setup_entry(hass: HomeAssistant, entry: BrokerConfigEntry) -> bool:
    """Start the broker. It starts without the NAS too, and keeps what it hears."""
    broker = entry.runtime_data = Broker(hass, entry, Store(entry.data))
    await hass.async_add_executor_job(broker.restore)
    await broker.restore_events()
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    entry.async_create_background_task(hass, broker.record(), "energy_broker record")
    entry.async_create_background_task(hass, broker.keep_synced(), "energy_broker sync")
    entry.async_on_unload(hass.bus.async_listen(events.OVERLOAD_EVENT, broker.overloaded))
    entry.async_on_unload(hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STOP, broker.stop))
    return True


async def async_unload_entry(hass: HomeAssistant, entry: BrokerConfigEntry) -> bool:
    """Stop the broker."""
    unloaded = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unloaded:
        await entry.runtime_data.stop()
    return unloaded


async def async_remove_entry(hass: HomeAssistant, _entry: BrokerConfigEntry) -> None:
    """Leave nothing behind on Home Assistant's disk."""
    await hass.async_add_executor_job(partial(journal_path(hass).unlink, missing_ok=True))
    await Saved[list[list[Any]]](hass, 1, f"{DOMAIN}.events").async_remove()
