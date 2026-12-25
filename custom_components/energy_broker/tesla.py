"""The Powerwall, from the entities of the Powerwall TEDAPI integration.

Their states are read and nothing else: this opens no connection to the Powerwall and calls no
action. What the battery takes and gives in the house's balance stays SPAN's, which counts it at
the breaker; Tesla counts nearer to the battery.
"""

from __future__ import annotations

import math
from collections.abc import Callable, Iterator
from datetime import datetime
from typing import NamedTuple

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import PERCENTAGE, UnitOfEnergy, UnitOfPower, UnitOfTemperature
from homeassistant.core import HomeAssistant, State
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.util.unit_conversion import (
    BaseUnitConverter,
    EnergyConverter,
    PowerConverter,
    TemperatureConverter,
)

from .store import Series

DOMAIN = "tesla_tedapi"
SOURCE = "tesla"
DEVICE = "Powerwall"
UNKNOWN = ("unknown", "unavailable")

# The power is kept at every report, also when it is the same: it shows that Tesla was heard.
HEARTBEAT = "battery_power"
CHARGED = "battery_energy_charged"
DISCHARGED = "battery_energy_discharged"
# What is kept, by translation key, and the unit it is kept in.
NUMBERS = {
    HEARTBEAT: UnitOfPower.WATT,  # positive while the battery gives
    "battery_energy_remaining": UnitOfEnergy.KILO_WATT_HOUR,
    "battery_full_capacity": UnitOfEnergy.KILO_WATT_HOUR,
    "battery_soe": PERCENTAGE,  # of everything
    "battery_level": PERCENTAGE,  # as Tesla's app shows it, without the lowest 5%
    CHARGED: UnitOfEnergy.KILO_WATT_HOUR,
    DISCHARGED: UnitOfEnergy.KILO_WATT_HOUR,
}
PACK_NUMBERS = {
    "unit_pack_discharged": UnitOfEnergy.KILO_WATT_HOUR,
    "unit_pack_temperature": UnitOfTemperature.CELSIUS,
}
# What a pack holds is an attribute of its capacity, always in kWh.
PACK_HOLDS = "unit_pack_capacity"
_CONVERTERS: dict[str, type[BaseUnitConverter]] = {
    UnitOfPower.WATT: PowerConverter,
    UnitOfEnergy.KILO_WATT_HOUR: EnergyConverter,
    UnitOfTemperature.CELSIUS: TemperatureConverter,
}
SETTINGS = (
    ("select", "operation_mode"),
    ("number", "backup_reserve"),
    ("select", "grid_export"),
    ("switch", "grid_charging"),
    ("switch", "storm_watch"),
)


class Setting(NamedTuple):
    """What something is set to, and since when."""

    at: datetime
    source: str
    name: str
    value: str


def entries(hass: HomeAssistant) -> list[ConfigEntry]:
    """Return the Powerwalls set up through TEDAPI, also those that are switched off."""
    return hass.config_entries.async_entries(DOMAIN, include_ignore=False)


def _entities(hass: HomeAssistant) -> Iterator[tuple[er.RegistryEntry, State]]:
    registry = er.async_get(hass)
    for entry in entries(hass):
        for entity in er.async_entries_for_config_entry(registry, entry.entry_id):
            if state := hass.states.get(entity.entity_id):
                yield entity, state


def settings(hass: HomeAssistant) -> Iterator[Setting]:
    """Return what the Powerwall is set to, as far as it is known."""
    for entity, state in _entities(hass):
        key = entity.translation_key or ""
        if (entity.domain, key) in SETTINGS and state.state not in UNKNOWN:
            yield Setting(state.last_changed, SOURCE, key, state.state)


def number(state: State, unit: str) -> float | None:
    """Return a state in the unit it is kept in, whichever unit Home Assistant shows."""
    try:
        value = float(state.state)
    except ValueError:
        return None
    shown = state.attributes.get("unit_of_measurement")
    if shown and shown != unit and unit in _CONVERTERS:
        value = round(_CONVERTERS[unit].convert(value, shown, unit), 6)
    return value if math.isfinite(value) else None


class TeslaTap:
    """The Powerwall's readings."""

    def __init__(
        self, series: Callable[[Series], int], record: Callable[[int, float, float], None]
    ) -> None:
        """`series` numbers a series; `record` takes its number, the time and the value."""
        self._series = series
        self._record = record
        self._values: dict[str, float] = {}
        self._reports: dict[str, float] = {}
        self.last = 0.0

    def read(self, hass: HomeAssistant) -> None:
        """Take what was reported since the last time.

        A report counts also when nothing changed: an idle battery stays at 0 W for hours.
        """
        packs = self._packs(hass)
        for entity, state in _entities(hass):
            found = self._value(entity, state)
            if entity.domain != "sensor" or found is None:
                continue
            quantity, value = found
            if value is None:
                # When it comes back, it is recorded even if it is the same.
                self._values.pop(entity.entity_id, None)
                continue
            at = state.last_reported.timestamp()
            if at <= self._reports.get(entity.entity_id, 0.0):
                continue
            self._reports[entity.entity_id] = at
            self.last = max(self.last, at)
            if quantity == HEARTBEAT or value != self._values.get(entity.entity_id):
                self._values[entity.entity_id] = value
                pack = packs.get(entity.device_id or "")
                label = f"{pack} {quantity}" if quantity.startswith("pack_") else quantity
                self._record(self._series(Series(SOURCE, DEVICE, label)), at, value)

    @staticmethod
    def _value(entity: er.RegistryEntry, state: State) -> tuple[str, float | None] | None:
        """Return what an entity measures and its value, or None if it is not kept."""
        key = entity.translation_key or ""
        if key in NUMBERS:
            return key, number(state, NUMBERS[key])
        if key in PACK_NUMBERS:
            return key.removeprefix("unit_"), number(state, PACK_NUMBERS[key])
        if key == PACK_HOLDS:
            holds = state.attributes.get("remaining_kwh")
            if state.state in UNKNOWN or not isinstance(holds, int | float):
                return "pack_energy", None
            return "pack_energy", float(holds)
        return None

    @staticmethod
    def _packs(hass: HomeAssistant) -> dict[str, str]:
        """Name each battery by its model, with a number where two would read the same.

        Their names in Home Assistant can be changed, and their ids are serial numbers.
        """
        registry = dr.async_get(hass)
        owners = {one.device_id for one, _ in _entities(hass) if one.translation_key == PACK_HOLDS}
        devices = [
            found
            for one in owners
            if one and (found := registry.async_get(one, include_child_devices=False))
        ]
        names: dict[str, str] = {}
        for device in sorted(devices, key=lambda one: sorted(one.identifiers)):
            base = label = device.model or "Battery"
            count = 1
            while label in names.values():
                count += 1
                label = f"{base} #{count}"
            names[device.id] = label
        return names
