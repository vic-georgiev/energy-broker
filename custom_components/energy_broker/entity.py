"""What the broker's entities share."""

from __future__ import annotations

from homeassistant.const import EntityCategory
from homeassistant.helpers.device_registry import DeviceEntryType, DeviceInfo
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from . import DOMAIN, Broker, BrokerConfigEntry


class BrokerEntity(CoordinatorEntity[Broker]):
    """One figure about the broker itself."""

    _attr_has_entity_name = True
    _attr_entity_category: EntityCategory | None = EntityCategory.DIAGNOSTIC

    def __init__(self, entry: BrokerConfigEntry, key: str) -> None:
        """Name it by its key."""
        super().__init__(entry.runtime_data)
        self._attr_translation_key = key
        self._attr_unique_id = f"{entry.entry_id}_{key}"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, entry.entry_id)},
            name="Energy broker",
            entry_type=DeviceEntryType.SERVICE,
        )
