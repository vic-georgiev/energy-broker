"""The house's power events, for automations and the logbook."""

from __future__ import annotations

from homeassistant.components.event import EventEntity
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from . import BrokerConfigEntry, events
from .entity import BrokerEntity

_LASTING = (events.OUTAGE, events.GRID_SERVICE, events.BATTERY_HELD, events.PANEL_SILENT)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: BrokerConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Add the entity."""
    async_add_entities([PowerEvent(entry, "power_event")])


class PowerEvent(BrokerEntity, EventEntity):
    """The latest event."""

    _attr_entity_category = None
    _attr_event_types = [
        *(f"{kind}_{part}" for kind in _LASTING for part in ("started", "ended")),
        events.OVERLOAD,
    ]

    async def async_added_to_hass(self) -> None:
        """Listen for events."""
        await super().async_added_to_hass()
        self.async_on_remove(self.coordinator.on_event(self._happened))

    @callback
    def _happened(self, event: events.Event) -> None:
        part = {True: "_started", False: "_ended", None: ""}[event.active]
        self._trigger_event(event.kind + part, {"device": event.device, "detail": event.detail})
        self.async_write_ha_state()
