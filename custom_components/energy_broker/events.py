"""What happens to the house's power: outages, grid services, overloads, silent panels."""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from datetime import datetime
from typing import Any, NamedTuple

from homeassistant.core import HomeAssistant, State
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util

SPAN = "span_panel"
TESLA = "tesla_tedapi"
OUTAGE = "outage"
GRID_SERVICE = "grid_service"
# Kept full by Max backup or Storm Watch; the grid is there.
BATTERY_HELD = "battery_held"
OVERLOAD = "overload"
PANEL_SILENT = "panel_silent"
# These keep every reading around them.
DETAILED = (OUTAGE, OVERLOAD)

# Sent by the SPAN integration's current monitoring, where that is switched on.
OVERLOAD_EVENT = "span_panel_current_alert"

# Which entity tells of which event, and its states while it lasts and while not. Several may
# tell of the same one: it lasts while any of them says so.
_SIGNS = {
    (SPAN, "dsm_grid_state"): (OUTAGE, {"dsm_off_grid": True, "dsm_on_grid": False}),
    ("powerwall", "grid_status"): (OUTAGE, {"off": True, "on": False}),
    (TESLA, "grid_connected"): (OUTAGE, {"off": True, "on": False}),
    ("powerwall", "grid_services_active"): (GRID_SERVICE, {"on": True, "off": False}),
    (TESLA, "vpp_event_active"): (GRID_SERVICE, {"on": True, "off": False}),
    (TESLA, "backup_event"): (BATTERY_HELD, {"on": True, "off": False}),
}
_WHERE = {OUTAGE: "House", GRID_SERVICE: "Powerwall", BATTERY_HELD: "Powerwall"}


class Event(NamedTuple):
    """Something began, ended, or both at once (`active` is None)."""

    at: datetime
    kind: str
    device: str
    active: bool | None
    detail: str | None = None


class Signs:
    """What the house's integrations say is going on."""

    def __init__(self) -> None:
        """Start with nothing known."""
        self._planned_end: datetime | None = None

    def seen(self, hass: HomeAssistant) -> Iterator[Event]:
        """Tell for every kind of event whether it is on, and since when."""
        registry = er.async_get(hass)
        found: dict[str, list[tuple[bool, datetime]]] = {}
        about: dict[str, State] = {}
        for domain in {domain for domain, _ in _SIGNS}:
            for entry in hass.config_entries.async_entries(domain):
                for entity in er.async_entries_for_config_entry(registry, entry.entry_id):
                    key = entity.translation_key or ""
                    state = hass.states.get(entity.entity_id)
                    if state is None:
                        continue
                    if domain == TESLA:
                        about[key] = state
                    kind, states = _SIGNS.get((domain, key), (None, {}))
                    if kind and state.state in states:
                        found.setdefault(kind, []).append((states[state.state], state.last_changed))
        for kind, signs in found.items():
            active = any(on for on, _ in signs)
            times = [at for on, at in signs if on is active]
            at = min(times) if active else max(times)
            at, detail = self._told(kind, active, at, about)
            yield Event(at, kind, _WHERE[kind], active, detail)

    def _told(
        self, kind: str, active: bool, at: datetime, about: Mapping[str, State]
    ) -> tuple[datetime, str | None]:
        """Take an event's own times where Tesla gives them, and what it is about."""
        if kind == OUTAGE:
            run = about.get("grid_connected")
            chosen = active and run is not None and run.attributes.get("off_grid_run") is True
            return at, "chosen: Go off-grid" if chosen else None
        # Tesla is asked every 5 minutes around an event, so its own times are the better ones.
        # An event can end early, though, and is then over when Tesla says so.
        start = end = what = None
        if kind == GRID_SERVICE and (event := about.get("vpp_event")):
            start, end = event.state, event.attributes.get("end")
        elif kind == BATTERY_HELD and (event := about.get("backup_event")):
            start, end = event.attributes.get("start"), event.attributes.get("end")
            what = event.attributes.get("kind")
        begins, ends = (dt_util.parse_datetime(str(one)) for one in (start, end))
        if active:
            if kind == GRID_SERVICE:
                self._planned_end = ends
            parts = (what, f"planned until {ends.isoformat()}" if ends else None)
            return min(at, begins or at), ", ".join(filter(None, parts)) or None
        if kind == GRID_SERVICE and self._planned_end:
            at = min(at, self._planned_end)
        return at, None


def overload(data: Mapping[str, Any]) -> Event | None:
    """Read an alert of the SPAN integration's current monitoring; its tests do not count."""
    if data.get("test"):
        return None
    return Event(
        dt_util.utcnow(),
        OVERLOAD,
        str(data.get("alert_name")),
        None,
        f"{data.get('alert_type')}: {data.get('current_a')} A, "
        f"{data.get('utilization_pct')}% of {data.get('monitoring_rating_a')} A",
    )
