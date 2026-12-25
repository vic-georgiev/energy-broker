"""The house's power by the minute, and how the broker is doing."""

from __future__ import annotations

from datetime import datetime

from homeassistant.components.sensor import SensorDeviceClass, SensorEntity, SensorStateClass
from homeassistant.const import PERCENTAGE, UnitOfPower
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from . import BrokerConfigEntry
from .entity import BrokerEntity
from .power import names
from .rates import PLANS, Period
from .store import Series


async def async_setup_entry(
    hass: HomeAssistant,
    entry: BrokerConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Add the sensors."""
    async_add_entities(
        [
            Count(entry, "waiting"),
            Count(entry, "lost"),
            Synced(entry, "synced"),
            Price(entry, "buy"),
            Price(entry, "sell"),
            RatePlan(entry, "plan"),
            RatePeriod(entry, "period"),
            RateUntil(entry, "rate_until"),
            Difference(entry, "difference"),
        ]
    )
    broker = entry.runtime_data
    known: dict[tuple[str, ...], Power] = {}

    @callback
    def add_new() -> None:
        """Add a sensor for each power that is met for the first time, and follow its name."""
        new = []
        for series, name in names(broker.data.power).items():
            if (sensor := known.get(series[:3])) is None:
                sensor = known[series[:3]] = Power(entry, series, name)
                new.append(sensor)
            elif sensor.series != series:
                sensor.follow(series, name)
        async_add_entities(new)

    entry.async_on_unload(broker.async_add_listener(add_new))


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


class Price(BrokerEntity, SensorEntity):
    """What a kWh costs now, or earns when sent to the grid."""

    _attr_entity_category = None
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_native_unit_of_measurement = "USD/kWh"
    _attr_suggested_display_precision = 4

    @property
    def native_value(self) -> float | None:
        """The price this sensor is named for."""
        value: float | None = getattr(self.coordinator.data.rate, str(self.translation_key), None)
        return value


class RatePlan(BrokerEntity, SensorEntity):
    """The plan that holds, since when, and what confirms it."""

    _attr_device_class = SensorDeviceClass.ENUM
    _attr_options = list(PLANS)

    @property
    def native_value(self) -> str | None:
        """The plan."""
        plan = self.coordinator.data.plan
        return plan.name if plan else None

    @property
    def extra_state_attributes(self) -> dict[str, str] | None:
        """Its first day and who confirmed it."""
        plan = self.coordinator.data.plan
        return {"since": plan.since.isoformat(), "confirmed": plan.confirmed} if plan else None


class RatePeriod(BrokerEntity, SensorEntity):
    """Whether it is peak time."""

    _attr_entity_category = None
    _attr_device_class = SensorDeviceClass.ENUM
    _attr_options = [one.value for one in Period]

    @property
    def native_value(self) -> str | None:
        """The period."""
        rate = self.coordinator.data.rate
        return rate.period.value if rate else None


class RateUntil(BrokerEntity, SensorEntity):
    """When the price changes next."""

    _attr_entity_category = None
    _attr_device_class = SensorDeviceClass.TIMESTAMP

    @property
    def native_value(self) -> datetime | None:
        """The time."""
        return self.coordinator.data.rate_until


class Difference(BrokerEntity, SensorEntity):
    """How far SPAN's grid energy is from SMUD's over the last week."""

    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_native_unit_of_measurement = PERCENTAGE
    _attr_suggested_display_precision = 1

    @property
    def native_value(self) -> float | None:
        """The difference."""
        return self.coordinator.data.difference


class Power(BrokerEntity, SensorEntity):
    """One power, averaged over the last full minute."""

    _attr_device_class = SensorDeviceClass.POWER
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_native_unit_of_measurement = UnitOfPower.WATT
    _attr_entity_category = None

    def __init__(self, entry: BrokerConfigEntry, series: Series, name: str) -> None:
        """Name it after its circuit."""
        super().__init__(entry, f"{series.device} {series.quantity}")
        self.follow(series, name)

    def follow(self, series: Series, name: str) -> None:
        """Show this series, by this name."""
        self.series = series
        self._attr_name = name

    @property
    def available(self) -> bool:
        """Whether its panel is heard."""
        return super().available and self.series in self.coordinator.data.power

    @property
    def native_value(self) -> int | None:
        """The average."""
        return self.coordinator.data.power.get(self.series)
