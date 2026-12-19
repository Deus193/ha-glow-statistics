"""Current UK day and tariff polling, independent of the recorder import."""

from __future__ import annotations

import logging
from datetime import UTC, date, datetime, timedelta
from math import isfinite

from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from .api import GlowAuthError, GlowError
from .const import DOMAIN, TARIFF_TZ
from .coordinator import GlowCoordinator, Stream
from .octopus import OctopusError
from .statistics import glow_or_rate
from .tariffs import Prices

_LOGGER = logging.getLogger(__name__)


class LiveMeter:
    """Keep each meter's two requests on independent refresh schedules."""

    def __init__(self, history: GlowCoordinator, stream: Stream) -> None:
        self.history = history
        self.stream = stream
        self.slots: dict[datetime, float] = {}
        # Glow's half-hourly cost of today (pence), for split tariffs; empty without a cost resource.
        self.cost_slots: dict[datetime, float] = {}
        self._last_tariff: tuple[date, Prices] | None = None
        self.usage = DataUpdateCoordinator[tuple[date, float | None]](
            history.hass,
            _LOGGER,
            name=f"{DOMAIN}_{stream.key}_today",
            config_entry=history.config_entry,
            update_interval=history.update_interval,
            update_method=self._usage,
        )
        self.tariff = DataUpdateCoordinator[tuple[date, Prices | None]](
            history.hass,
            _LOGGER,
            name=f"{DOMAIN}_{stream.key}_tariff",
            config_entry=history.config_entry,
            update_interval=history.update_interval,
            update_method=self._tariff,
        )

    async def _usage(self) -> tuple[date, float | None]:
        now = dt_util.utcnow()
        day = now.astimezone(TARIFF_TZ).date()
        start = datetime.combine(day, datetime.min.time(), TARIFF_TZ).astimezone(UTC)
        try:
            readings = await self.history.client.get_readings(self.stream.resource.resource_id, start, now)
        except GlowAuthError as err:
            raise ConfigEntryAuthFailed(str(err)) from err
        except GlowError as err:
            raise UpdateFailed(str(err)) from err
        # Keep earlier samples if a later response omits them. Never carry them across midnight.
        self.slots = {t: v for t, v in self.slots.items() if start <= t < now}
        self.slots.update(
            {
                t: max(0.0, v)
                for t, v in readings.items()
                if start <= t and t + timedelta(minutes=30) <= now and isfinite(v)
            }
        )
        await self._cost(start, now)
        return day, sum(self.slots.values()) if self.slots else None

    async def _cost(self, start: datetime, now: datetime) -> None:
        """Today's half-hourly cost from Glow. Without it, cost today uses the rate in force."""
        self.cost_slots = {t: v for t, v in self.cost_slots.items() if start <= t < now}
        if self.stream.cost_resource is None:
            return
        try:
            costs = await self.history.client.get_readings(self.stream.cost_resource.resource_id, start, now)
        except GlowAuthError as err:
            raise ConfigEntryAuthFailed(str(err)) from err
        except GlowError as err:
            _LOGGER.debug("Could not get today's cost for %s: %s", self.stream.energy_id, err)
            return
        self.cost_slots.update(
            {
                t: v
                for t, v in costs.items()
                if start <= t and t + timedelta(minutes=30) <= now and isfinite(v)
            }
        )

    def cost_today(self, prices: Prices) -> float:
        """Today's cost in GBP, standing charge included, from the usage seen so far."""
        if prices.source == "override" or not self.cost_slots:
            pence = sum(kwh * prices.rate_at(slot) for slot, kwh in self.slots.items())
            return (pence + prices.standing_charge) / 100
        pence = sum(
            glow_or_rate(kwh, self.cost_slots.get(slot), prices.unit_rate) for slot, kwh in self.slots.items()
        )
        return (pence + prices.standing_charge) / 100

    async def _tariff(self) -> tuple[date, Prices | None]:
        day = dt_util.now(TARIFF_TZ).date()
        stored = await self.history.async_stored()
        fallback = self.history._resolver(self.stream, stored).for_day(day)
        if (fallback and fallback.source == "override") or not self.stream.fuel.glow_tariff:
            # Export has no Glow tariff: only its overrides price it. Octopus Agile prices for
            # today and tomorrow are read first (they are published a day ahead).
            if fallback and fallback.half_hourly is not None:
                start = datetime.combine(day, datetime.min.time(), TARIFF_TZ).astimezone(UTC)
                try:
                    await self.history.async_octopus_rates(self.stream, start, start + timedelta(days=2))
                except OctopusError as err:
                    raise UpdateFailed(str(err)) from err
                fallback = self.history._resolver(self.stream, stored).for_day(day)
            return day, fallback
        try:
            tariff = await self.history.client.get_tariff(self.stream.resource.resource_id)
        except GlowAuthError as err:
            raise ConfigEntryAuthFailed(str(err)) from err
        except GlowError as err:
            raise UpdateFailed(str(err)) from err
        if tariff is None:
            # A live change may not have reached the history import yet.
            if self._last_tariff and self._last_tariff[0] == day:
                return self._last_tariff
            return day, fallback
        self._last_tariff = day, Prices(tariff.standing_charge, tariff.unit_rate, "api")
        return self._last_tariff
