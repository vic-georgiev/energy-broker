"""One broker for the house's energy data: live readings and metered energy to the NAS."""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from functools import partial

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EVENT_HOMEASSISTANT_STOP, Platform
from homeassistant.core import Event, HomeAssistant
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator
from homeassistant.util import dt as dt_util

from . import span_cloud, utility
from .buffer import Buffer
from .span_local import PanelTap, coordinator, panel_entries
from .store import UNAVAILABLE, Series, Store

_LOGGER = logging.getLogger(__name__)

DOMAIN = "energy_broker"
PLATFORMS = (Platform.BINARY_SENSOR, Platform.SENSOR)

# A day at the 35 readings a second measured on both panels: 55 MB, and only while the
# NAS is away.
BUFFER_LIMIT = 3_100_000
WRITE_EVERY = 5
SYNC_EVERY = timedelta(hours=6)
RETRY_SYNC = timedelta(minutes=10)
# Main power changes every second or two, so a panel this quiet has stopped.
SILENT_AFTER = 60
NOTICE_AFTER = 600

type BrokerConfigEntry = ConfigEntry[Broker]


@dataclass(frozen=True)
class Status:
    """How the broker is doing."""

    nas: bool = False
    silent: tuple[str, ...] = ()
    waiting: int = 0
    lost: int = 0
    synced: datetime | None = None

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
        self._known: dict[Series, int] = {}
        self._taps: dict[str, PanelTap] = {}
        self._writing = asyncio.Lock()
        self._nas = False
        self._synced: datetime | None = None
        self._good = time.time()

    def _number(self, series: Series) -> int:
        return self._known.setdefault(series, len(self._known))

    def listen(self) -> None:
        """Follow every panel's current connection."""
        entries = {entry.entry_id: entry for entry in panel_entries(self.hass)}
        for gone in self._taps.keys() - entries.keys():
            self._taps.pop(gone).stop()
        for entry_id, entry in entries.items():
            tap = self._taps.setdefault(entry_id, PanelTap(self._number, self.buffer.add))
            source = coordinator(entry)
            tap.watch(getattr(source.client, "adapter", None) if source else None)

    async def write(self) -> None:
        """Send what waits to the NAS, oldest first, until none is left or it fails."""
        async with self._writing:
            known = list(self._known)
            try:
                while (batch := self.buffer.oldest()) is not None:
                    await self.store.add_readings(known, batch)
                    self.buffer.written(batch)
                    known = list(self._known)
                self._nas = True
            except UNAVAILABLE as err:
                if self._nas:
                    _LOGGER.warning("The NAS does not take readings; keeping them: %s", err)
                self._nas = False

    def report(self) -> None:
        """Publish the state, and raise a notice when recording has stopped for a while."""
        now = time.time()
        titles = {entry.entry_id: entry.title for entry in panel_entries(self.hass)}
        silent = tuple(
            titles[entry_id]
            for entry_id, tap in self._taps.items()
            if now - tap.last > SILENT_AFTER
        )
        status = Status(self._nas, silent, len(self.buffer), self.buffer.lost, self._synced)
        self.async_set_updated_data(status)
        if status.recording:
            self._good = now
            ir.async_delete_issue(self.hass, DOMAIN, "not_recording")
        elif now - self._good > NOTICE_AFTER:
            ir.async_create_issue(
                self.hass,
                DOMAIN,
                "not_recording",
                is_fixable=False,
                severity=ir.IssueSeverity.WARNING,
                translation_key="not_recording",
                translation_placeholders={
                    "what": ", ".join((*(() if self._nas else ("NAS",)), *silent))
                },
            )

    async def record(self) -> None:
        """Listen and write, for as long as Home Assistant runs."""
        while True:
            self.listen()
            await self.write()
            self.report()
            await asyncio.sleep(WRITE_EVERY)

    async def sync(self) -> bool:
        """Copy the metered energy; whether all of it worked."""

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
                partial(span_cloud.sync, self.hass, entry, self.store),
            )
            for entry in panel_entries(self.hass)
        ]
        done.append(await attempt("Utility meters", partial(utility.sync, self.hass, self.store)))
        if all(done):
            self._synced = dt_util.utcnow()
        return all(done)

    async def keep_synced(self) -> None:
        """Copy the metered energy every few hours."""
        # The panels' first readings show that the SPAN integration is ready.
        while not self._nas or not all(tap.last for tap in self._taps.values()):
            await asyncio.sleep(WRITE_EVERY)
        while True:
            wait = SYNC_EVERY if await self.sync() else RETRY_SYNC
            await asyncio.sleep(wait.total_seconds())

    async def stop(self, _event: Event | None = None) -> None:
        """Stop listening and write what is left."""
        for tap in self._taps.values():
            tap.stop()
        await self.write()
        await self.store.close()


async def async_setup_entry(hass: HomeAssistant, entry: BrokerConfigEntry) -> bool:
    """Start the broker. It starts without the NAS too, and keeps what it hears."""
    broker = entry.runtime_data = Broker(hass, entry, Store(entry.data))
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    entry.async_create_background_task(hass, broker.record(), "energy_broker record")
    entry.async_create_background_task(hass, broker.keep_synced(), "energy_broker sync")
    entry.async_on_unload(hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STOP, broker.stop))
    return True


async def async_unload_entry(hass: HomeAssistant, entry: BrokerConfigEntry) -> bool:
    """Stop the broker."""
    unloaded = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unloaded:
        await entry.runtime_data.stop()
    return unloaded
