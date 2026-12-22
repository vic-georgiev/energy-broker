"""Whether the readings reach the NAS."""

from __future__ import annotations

from typing import Any

from homeassistant.components.binary_sensor import BinarySensorDeviceClass, BinarySensorEntity
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from . import BrokerConfigEntry
from .entity import BrokerEntity


async def async_setup_entry(
    hass: HomeAssistant,
    entry: BrokerConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Add the sensor."""
    async_add_entities([Recording(entry, "recording")])


class Recording(BrokerEntity, BinarySensorEntity):
    """On while every panel's readings reach the NAS."""

    _attr_device_class = BinarySensorDeviceClass.RUNNING

    @property
    def is_on(self) -> bool:
        """Whether nothing is missing."""
        return self.coordinator.data.recording

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """What is missing."""
        return {"nas": self.coordinator.data.nas, "silent": list(self.coordinator.data.silent)}
