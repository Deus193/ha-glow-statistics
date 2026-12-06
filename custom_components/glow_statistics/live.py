"""Independent current-day and tariff polling, separate from historical writes."""
from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import TYPE_CHECKING

from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from .api import GlowAuthError, GlowError
from .const import CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL, DOMAIN, TARIFF_TZ, CONF_OVERRIDES
from .tariffs import Prices, TariffResolver, overrides_for
from .reliability import SLOT, ReadingCache

if TYPE_CHECKING:
    from .api import GlowClient
    from .coordinator import GlowConfigEntry, Stream
    from homeassistant.core import HomeAssistant

_LOGGER = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class DailyReading:
    day: date
    kwh: float | None
    last_reading: datetime | None
    slots_received: int
    slots_expected: int


def daily_summary(day: date, start: datetime, end: datetime, slots: dict[datetime, float]) -> DailyReading:
    """Count completed half-hours only, including valid zero values."""
    valid = {t: v for t, v in slots.items() if start <= t and t + SLOT <= end}
    expected = max(0, int((end - start) / SLOT))
    return DailyReading(
        day=day,
        kwh=round(sum(max(v, 0.0) for v in valid.values()), 3) if valid else None,
        last_reading=max(valid) + SLOT if valid else None,
        slots_received=len(valid),
        slots_expected=expected,
    )


def live_cost(usage: DailyReading, prices: Prices | None) -> float | None:
    if usage.kwh is None or prices is None:
        return None
    return round((usage.kwh * prices.unit_rate + prices.standing_charge) / 100, 6)


class ConsumptionCoordinator(DataUpdateCoordinator[DailyReading]):
    """One meter's current day, with no dependency on historical import success."""

    def __init__(self, hass: HomeAssistant, entry: GlowConfigEntry, client: GlowClient,
                 stream: Stream, cache: ReadingCache) -> None:
        super().__init__(
            hass, _LOGGER, config_entry=entry, name=f"{DOMAIN}_{stream.key}_current",
            update_interval=timedelta(minutes=entry.options.get(CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL)),
        )
        self.client = client
        self.stream = stream
        self.cache = cache
        self._slots: dict[datetime, float] = {}
        self._day: date | None = None

    async def _async_update_data(self) -> DailyReading:
        now = dt_util.utcnow()
        day = now.astimezone(TARIFF_TZ).date()
        start = datetime.combine(day, datetime.min.time(), TARIFF_TZ).astimezone(UTC)
        end = now.replace(minute=(now.minute // 30) * 30, second=0, microsecond=0)
        rid = self.stream.resource.resource_id
        if self._day != day:
            self._slots = {}
            self._day = day
        try:
            cached = await self.hass.async_add_executor_job(self.cache.read, rid, start, end)
            self._slots = cached | self._slots
            if start < end:
                async def persist(slots):
                    await self.hass.async_add_executor_job(self.cache.save, rid, slots)

                await self.client.get_readings(rid, start, end, persist=persist)
                # The persisted cache is authoritative, including accepted corrections.
                self._slots = await self.hass.async_add_executor_job(self.cache.read, rid, start, end)
            return daily_summary(day, start, end, self._slots)
        except GlowAuthError as err:
            raise ConfigEntryAuthFailed(str(err)) from err
        except GlowError as err:
            raise UpdateFailed("Current-day reading request failed") from err


class TariffCoordinator(DataUpdateCoordinator[Prices | None]):
    """Fetch current prices independently from current or historical usage."""

    def __init__(self, hass: HomeAssistant, entry: GlowConfigEntry, client: GlowClient, stream: Stream) -> None:
        super().__init__(
            hass, _LOGGER, config_entry=entry, name=f"{DOMAIN}_{stream.key}_tariff",
            update_interval=timedelta(minutes=60),
        )
        self.client = client
        self.stream = stream
        self.entry = entry

    async def _async_update_data(self) -> Prices | None:
        today = dt_util.now(TARIFF_TZ).date()
        overrides = overrides_for(self.entry.options.get(CONF_OVERRIDES, []), self.stream.fuel.tariff_fuel)
        override = TariffResolver(overrides, []).for_day(today)
        if override is not None:
            return override
        try:
            tariff = await self.client.get_tariff(self.stream.resource.resource_id)
        except GlowAuthError as err:
            raise ConfigEntryAuthFailed(str(err)) from err
        except GlowError as err:
            raise UpdateFailed("Tariff request failed") from err
        if tariff is None:
            raise UpdateFailed("No current tariff returned by Glow")
        return Prices(tariff.standing_charge, tariff.unit_rate, "api")
