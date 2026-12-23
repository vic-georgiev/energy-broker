"""What happens to the house's power: outages, grid services, overloads, silent panels."""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from datetime import datetime
from typing import Any, NamedTuple

from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util

SPAN = "span_panel"
OUTAGE = "outage"
GRID_SERVICE = "grid_service"
OVERLOAD = "overload"
PANEL_SILENT = "panel_silent"
# These keep every reading around them.
DETAILED = (OUTAGE, OVERLOAD)

# Sent by the SPAN integration's current monitoring, where that is switched on.
OVERLOAD_EVENT = "span_panel_current_alert"

# Which entity tells of which event, and its states while it lasts and while not.
_SIGNS = {
    (SPAN, "dsm_grid_state"): (OUTAGE, {"dsm_off_grid": True, "dsm_on_grid": False}),
    ("powerwall", "grid_status"): (OUTAGE, {"off": True, "on": False}),
    ("powerwall", "grid_services_active"): (GRID_SERVICE, {"on": True, "off": False}),
}


class Event(NamedTuple):
    """Something began, ended, or both at once (`active` is None)."""

    at: datetime
    kind: str
    device: str
    active: bool | None
    detail: str | None = None


def seen(hass: HomeAssistant) -> Iterator[Event]:
    """Tell for every sign whether its event is on, and since when."""
    registry = er.async_get(hass)
    for domain in {domain for domain, _ in _SIGNS}:
        for entry in hass.config_entries.async_entries(domain):
            for entity in er.async_entries_for_config_entry(registry, entry.entry_id):
                kind, states = _SIGNS.get((domain, entity.translation_key or ""), (None, {}))
                state = hass.states.get(entity.entity_id)
                if kind and state and state.state in states:
                    device = entry.title if domain == SPAN else "Powerwall"
                    yield Event(state.last_changed, kind, device, states[state.state])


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
