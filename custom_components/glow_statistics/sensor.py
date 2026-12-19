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
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.device_registry import DeviceEntryType, DeviceInfo
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.event import async_track_utc_time_change
from homeassistant.helpers.update_coordinator import CoordinatorEntity
from homeassistant.util import dt as dt_util

from .const import CONF_SHOW_PANEL, DEFAULT_SHOW_PANEL, DOMAIN, NAME, PANEL_URL_PATH, TARIFF_TZ
from .coordinator import GlowConfigEntry, StreamData
from .live import LiveMeter
from .statistics import CURRENCY

PARALLEL_UPDATES = 0
# Export's sensors: kWh exported today, money earned today and the export rate.
EXPORT_NAMES = {
    "consumption_today": "export_today",
    "cost_today": "export_earnings_today",
    "unit_rate": "export_rate",
}


def _has_time_rates(meter: LiveMeter) -> bool:
    data = meter.tariff.data
    return bool(data and data[1] and data[1].varies)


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
        value_fn=lambda d: round(d.today_kwh, 3) if d.today_kwh is not None else None,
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
        # With time-of-day rates, the rate of the band in force (re-checked every half hour).
        value_fn=lambda d: round(d.prices.rate_at(dt_util.utcnow()) / 100, 6) if d.prices else None,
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
    # Keep history scheduled even if all latest-reading entities are disabled.
    entry.async_on_unload(coordinator.async_add_listener(lambda: None))
    await coordinator.async_stored()
    entities = []
    meters = []
    for stream in coordinator.streams:
        live = LiveMeter(coordinator, stream)
        meters.append(live)
        entities.extend(
            GlowSensor(live, description)
            for description in SENSORS
            if (stream.cost_id or not description.cost_only)
            # Export has no standing charge.
            and not (stream.fuel.export and description.key == "standing_charge")
        )
        entry.async_create_background_task(hass, live.usage.async_refresh(), f"{DOMAIN}_{stream.key}_today")
        if stream.cost_id:
            entry.async_create_background_task(
                hass, live.tariff.async_refresh(), f"{DOMAIN}_{stream.key}_tariff"
            )

    @callback
    def on_the_half_hour(now: datetime) -> None:
        """Re-evaluate the UK date at midnight even when a poll is still pending, and the rate
        in force when an override's time-of-day rates switch (always on the half hour)."""
        local = now.astimezone(TARIFF_TZ)
        midnight = local.hour == 0 and local.minute == 0
        for meter in meters:
            if midnight:
                meter.usage.async_update_listeners()
            if meter.stream.cost_id and (midnight or _has_time_rates(meter)):
                meter.tariff.async_update_listeners()

    entry.async_on_unload(async_track_utc_time_change(hass, on_the_half_hour, minute=[0, 30], second=0))
    async_add_entities(entities)


class GlowSensor(CoordinatorEntity, SensorEntity):
    """A sensor driven by its own data source."""

    _attr_has_entity_name = True
    entity_description: GlowSensorDescription

    def __init__(self, live: LiveMeter, description: GlowSensorDescription) -> None:
        self._live = live
        stream = live.stream
        if description.key == "last_reading":
            super().__init__(live.history)
        elif description.resets_daily:
            super().__init__(live.usage)
        else:
            super().__init__(live.tariff)
        if stream.fuel.export and description.key in EXPORT_NAMES:
            description = replace(description, translation_key=EXPORT_NAMES[description.key])
        self.entity_description = description
        self._stream = stream
        entry = live.history.config_entry
        self._attr_unique_id = f"{entry.unique_id}_{stream.key}_{description.key}"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, f"{entry.unique_id}_{stream.key}")},
            name=f"{NAME} {stream.fuel.name.split()[0].capitalize()}"
            + (" export" if stream.fuel.export else "")
            + stream.label,
            manufacturer="Hildebrand",
            model=f"Glow DCC {stream.fuel.classifier}",
            entry_type=DeviceEntryType.SERVICE,
            # The device page's link opens the Glow Statistics page, where every setting is.
            configuration_url=f"homeassistant://{PANEL_URL_PATH}"
            if entry.options.get(CONF_SHOW_PANEL, DEFAULT_SHOW_PANEL)
            else None,
        )

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        if self.entity_description.key == "cost_today":
            self.async_on_remove(self._live.tariff.async_add_listener(self._handle_coordinator_update))

    @property
    def _data(self) -> StreamData | None:
        live = self._live
        if self.entity_description.key == "last_reading":
            return live.history.data.streams.get(self._stream.key) if live.history.data else None
        day = dt_util.now(TARIFF_TZ).date()
        result = StreamData(self._stream.energy_id, self._stream.cost_id)
        if self.entity_description.resets_daily:
            if not live.usage.data or live.usage.data[0] != day:
                return None
            result.today_kwh = live.usage.data[1]
        if self.entity_description.cost_only:
            if not live.tariff.last_update_success or not live.tariff.data or live.tariff.data[0] != day:
                return None
            result.prices = live.tariff.data[1]
            if result.prices and result.today_kwh is not None:
                # Half hour by half hour: Glow's own cost follows split tariffs, and an override's
                # time-of-day rates price each half hour by its band.
                result.today_cost = round(live.cost_today(result.prices), 6)
        return result

    @property
    def available(self) -> bool:
        """Available once a run has produced data for this stream."""
        return super().available and self._data is not None

    @property
    def native_value(self) -> float | datetime | None:
        """Value from the latest run."""
        data = self._data
        return self.entity_description.value_fn(data) if data else None

    @property
    def last_reset(self) -> datetime | None:
        """Daily totals restart at UK midnight."""
        if self.entity_description.resets_daily:
            return _today_start()
        return None
