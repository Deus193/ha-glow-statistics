"""Sensors: today's totals, current prices and the latest reading time.

The Energy dashboard should use the ``glow_statistics:*`` external statistics, which
place late readings in the hour they belong to. These sensors are for cards and
automations; their state classes are valid so Home Assistant records them as they are.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import UTC, datetime

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
    SensorStateClass,
)
from homeassistant.const import EntityCategory, UnitOfEnergy
from homeassistant.core import HomeAssistant
from homeassistant.helpers.device_registry import DeviceEntryType, DeviceInfo
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity
from homeassistant.util import dt as dt_util

from .const import DOMAIN, NAME, TARIFF_TZ
from .coordinator import GlowConfigEntry, GlowCoordinator, Stream, StreamData
from .live import live_cost
from .statistics import CURRENCY

PARALLEL_UPDATES = 0


def _today_start() -> datetime:
    today = dt_util.now(TARIFF_TZ).date()
    return datetime.combine(today, datetime.min.time(), TARIFF_TZ).astimezone(UTC)


@dataclass(frozen=True, kw_only=True)
class GlowSensorDescription(SensorEntityDescription):
    """Describes a Glow Statistics sensor."""

    value_fn: Callable[[StreamData], float | datetime | None]
    resets_daily: bool = False
    cost_only: bool = False


SENSORS: tuple[GlowSensorDescription, ...] = (
    GlowSensorDescription(
        key="consumption_today",
        translation_key="consumption_today",
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL,
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        suggested_display_precision=2,
        value_fn=lambda d: d.today_kwh,
        resets_daily=True,
    ),
    GlowSensorDescription(
        key="cost_today",
        translation_key="cost_today",
        device_class=SensorDeviceClass.MONETARY,
        state_class=SensorStateClass.TOTAL,
        native_unit_of_measurement=CURRENCY,
        suggested_display_precision=2,
        value_fn=lambda d: d.today_cost,
        resets_daily=True,
        cost_only=True,
    ),
    GlowSensorDescription(
        key="unit_rate",
        translation_key="unit_rate",
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=f"{CURRENCY}/{UnitOfEnergy.KILO_WATT_HOUR}",
        suggested_display_precision=4,
        value_fn=lambda d: round(d.prices.unit_rate / 100, 6) if d.prices else None,
        cost_only=True,
    ),
    GlowSensorDescription(
        key="standing_charge",
        translation_key="standing_charge",
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=f"{CURRENCY}/d",
        suggested_display_precision=4,
        value_fn=lambda d: round(d.prices.standing_charge / 100, 6) if d.prices else None,
        cost_only=True,
    ),
    GlowSensorDescription(
        key="last_reading",
        translation_key="last_reading",
        device_class=SensorDeviceClass.TIMESTAMP,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda d: d.last_reading,
    ),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: GlowConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Create sensors for every stream."""
    coordinator = entry.runtime_data
    async_add_entities(
        GlowSensor(coordinator, stream, description)
        for stream in coordinator.streams
        for description in SENSORS
        if stream.cost_id or not description.cost_only
    )


class GlowSensor(CoordinatorEntity, SensorEntity):
    """A value from the latest import."""

    _attr_has_entity_name = True
    entity_description: GlowSensorDescription

    def __init__(
        self, coordinator: GlowCoordinator, stream: Stream, description: GlowSensorDescription
    ) -> None:
        self._usage = coordinator.consumption[stream.key]
        self._tariff = coordinator.tariffs.get(stream.key)
        self._is_price = description.key in ("unit_rate", "standing_charge")
        self._is_cost = description.key == "cost_today"
        super().__init__(self._tariff if self._is_price else self._usage)
        if stream.fuel.tariff_fuel is None and description.key == "consumption_today":
            description = replace(description, translation_key="export_today")
        self.entity_description = description
        self._stream = stream
        entry = coordinator.config_entry
        self._attr_unique_id = f"{entry.unique_id}_{stream.key}_{description.key}"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, f"{entry.unique_id}_{stream.key}")},
            name=f"{NAME} {stream.fuel.name.split()[0].capitalize()}"
            + (" export" if stream.fuel.tariff_fuel is None else "")
            + stream.label,
            manufacturer="Hildebrand",
            model=f"Glow DCC {stream.fuel.classifier}",
            entry_type=DeviceEntryType.SERVICE,
        )

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        if self._is_cost and self._tariff is not None:
            self.async_on_remove(self._tariff.async_add_listener(self.async_write_ha_state))

    @property
    def available(self) -> bool:
        if not super().available or self.native_value is None:
            return False
        return not self._is_cost or (
            self._tariff is not None and self._tariff.last_update_success
        )

    @property
    def native_value(self) -> float | datetime | None:
        """Read independently refreshed consumption and prices."""
        if self._is_price:
            prices = self._tariff.data if self._tariff else None
            if prices is None:
                return None
            amount = prices.unit_rate if self.entity_description.key == "unit_rate" else prices.standing_charge
            return round(amount / 100, 6)
        usage = self._usage.data
        if usage is None or usage.day != dt_util.now(TARIFF_TZ).date():
            return None
        if self._is_cost:
            prices = self._tariff.data if self._tariff else None
            return live_cost(usage, prices)
        if self.entity_description.key == "last_reading":
            return usage.last_reading
        return usage.kwh

    @property
    def last_reset(self) -> datetime | None:
        """Daily totals restart at UK midnight."""
        if self.entity_description.resets_daily:
            return _today_start()
        return None
