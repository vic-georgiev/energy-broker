"""Every number the SPAN panels publish, taken from the SPAN integration as it arrives.

The integration keeps the only connection to each panel. This listens to what its library
already reports, and never sends anything.
"""

from __future__ import annotations

import math
import re
import time
from collections.abc import Callable, Iterator
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant

from .minutes import PRIVATE
from .store import Series

DOMAIN = "span_panel"
SOURCE = "span_local"
_TYPE = "energy.ebus.device."


def panel_entries(hass: HomeAssistant) -> list[ConfigEntry]:
    """Return the panels Home Assistant is set up to read."""
    return hass.config_entries.async_entries(DOMAIN, include_ignore=False, include_disabled=False)


def coordinator(entry: ConfigEntry) -> Any:
    """Return the integration's coordinator for a panel, or None while it is not loaded."""
    return getattr(getattr(entry, "runtime_data", None), "coordinator", None)


def model(adapter: Any) -> str:
    """Return the panel's model as SPAN's cloud writes it, such as `MAIN 40`."""
    root = adapter._controller.get_root(adapter._serial_number)
    return str(root.get_property("info", "model")).replace("_", " ")


def devices(adapter: Any) -> dict[str, tuple[str, str | None, tuple[int, ...] | None]]:
    """Return each device's label, name and breaker spaces, by its id.

    A label is the device's kind with what sets it apart: a circuit's spaces, the lugs'
    direction, and a number where two would still read the same.
    """
    root = adapter._controller.get_root(adapter._serial_number)
    found = {}
    taken: set[str] = set()
    for device in sorted((root, *adapter._children()), key=lambda one: str(one.device_id)):
        kind = str((device.description or {}).get("type", "")).removeprefix(_TYPE).split(".")[0]
        spaces = tuple(
            sorted(map(int, re.findall(r"\d+", device.get_property("info", "spaces") or "")))
        )
        detail = (
            "/".join(map(str, spaces)) or (device.get_property("info", "direction") or "").lower()
        )
        base = label = "panel" if device is root else f"{kind} {detail}".strip()
        number = 1
        while label in taken:
            number += 1
            label = f"{base} #{number}"
        taken.add(label)
        # The panel's own name is where the house is.
        name = None if device is root else device.get_property("info", "name")
        found[device.device_id] = (label, name, spaces or None)
    return found


def number(value: str | None) -> float | None:
    """Return the value as a number, if it is one."""
    try:
        found = float(value or "")
    except ValueError:
        return None
    return found if math.isfinite(found) else None


class PanelTap:
    """One panel's readings."""

    def __init__(
        self, series: Callable[[Series], int], record: Callable[[int, float, float], None]
    ) -> None:
        """`series` numbers a series; `record` takes its number, the time and the value."""
        self._series = series
        self._record = record
        self._adapter: Any = None
        self._stop: Callable[[], None] | None = None
        self._known: dict[tuple[str, str, str], int] = {}
        self.last = 0.0

    def watch(self, adapter: Any) -> None:
        """Listen to this adapter. The library replaces it when it rebuilds its connection."""
        if adapter is self._adapter or (adapter is not None and not adapter.is_ready()):
            return
        self.stop()
        if adapter is None:
            return
        self._adapter = adapter
        self._stop = adapter.register_property_callback(self._changed)
        # Only changes arrive from here on, so start from what holds now.
        for device, node, prop, value in list(self._current()):
            self._changed(device, node, prop, value)

    def stop(self) -> None:
        """Stop listening."""
        if self._stop is not None:
            self._stop()
        self._stop = self._adapter = None
        self._known.clear()

    def _current(self) -> Iterator[tuple[str, str, str, str]]:
        root = self._adapter._controller.get_root(self._adapter._serial_number)
        for device in (root, *self._adapter._children()):
            for node, props in device.properties.items():
                for prop, value in props.items():
                    yield device.device_id, node, prop, value

    def _changed(self, device: str, node: str, prop: str, value: str | None) -> None:
        reading = number(value)
        if reading is None or f"{node}/{prop}" in PRIVATE:
            return
        key = (device, node, prop)
        if key not in self._known and not self._describe(key):
            return
        self.last = time.time()
        self._record(self._known[key], self.last, reading)

    def _describe(self, key: tuple[str, str, str]) -> bool:
        """Give a series its number when first met, once the panel has described its device."""
        device, node, prop = key
        found = devices(self._adapter).get(device) if self._adapter.is_ready() else None
        if found is None:
            return False
        label, name, spaces = found
        self._known[key] = self._series(
            Series(SOURCE, model(self._adapter), f"{label} {node}/{prop}", name, spaces)
        )
        return True
