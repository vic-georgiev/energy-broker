"""What waits, what was lost, and when the metered energy was last copied."""

from __future__ import annotations

from datetime import datetime

from homeassistant.components.sensor import SensorDeviceClass, SensorEntity, SensorStateClass
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from . import BrokerConfigEntry
from .entity import BrokerEntity


async def async_setup_entry(
    hass: HomeAssistant,
    entry: BrokerConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Add the sensors."""
    async_add_entities([Count(entry, "waiting"), Count(entry, "lost"), Synced(entry, "synced")])


class Count(BrokerEntity, SensorEntity):
    """A number of readings."""

    _attr_state_class = SensorStateClass.MEASUREMENT

    @property
    def native_value(self) -> int:
        """The status field this sensor is named for."""
        value: int = getattr(self.coordinator.data, str(self.translation_key))
        return value


class Synced(BrokerEntity, SensorEntity):
    """When SPAN's history and the utility meters were last copied in full."""

    _attr_device_class = SensorDeviceClass.TIMESTAMP

    @property
    def native_value(self) -> datetime | None:
        """The time, once there is one."""
        return self.coordinator.data.synced
