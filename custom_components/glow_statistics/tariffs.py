"""Tariffs: dated per-fuel overrides set on the Glow Statistics page, with Glow's tariff as fallback.

Glow's tariff endpoint only tells the rate in force when it is asked. On a split
(time-of-use) tariff that changes during the day, so days priced from Glow use Glow's own
half-hourly cost where it has one (see ``statistics.hourly_costs``), and the rates recorded
here are a fallback.

An electricity or export override can have time-of-day rates: bands of UK clock time, on the
half hour, each with its own unit rate (for example 8.5p from 00:00 to 06:00). Its unit rate
covers the hours no band does.

An export override can instead follow Octopus Agile Outgoing: a price for every half hour, read
from Octopus for the user's region (see ``octopus.py``).
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import Any

from .const import TARIFF_TZ

# Option keys of one override
OV_FUEL = "fuel"
OV_START = "start"
OV_END = "end"
OV_STANDING = "standing_charge"  # pence per day, incl. VAT
OV_RATE = "unit_rate"  # pence per kWh, incl. VAT; with time rates, for the hours they leave out
OV_TIMES = "time_rates"  # electricity only, optional: a list of time bands
# Keys of one time band. Times are UK clock time "HH:MM" on the hour or half hour; a band whose
# end is not after its start runs past midnight ("23:30" to "05:30"), and "00:00" as the end is
# midnight at the end of the day.
TR_FROM = "from"
TR_TO = "to"
TR_RATE = "unit_rate"  # pence per kWh, incl. VAT
OV_OCTOPUS = "octopus"  # export only, optional: {"product": ..., "region": "C"}, Octopus Agile prices
OC_PRODUCT = "product"
OC_REGION = "region"

# A rate Glow returns to within this long is a split tariff switching rates, not news.
TARIFF_SEEN_FOR = timedelta(days=7)


def clock_minutes(text: str) -> int:
    """Minutes after midnight of "HH:MM"."""
    hours, minutes = text.split(":")
    return int(hours) * 60 + int(minutes)


@dataclass(frozen=True, slots=True)
class TimeRate:
    """A unit rate for part of every day, in UK clock time."""

    start: int  # minutes after UK midnight
    end: int  # minutes after UK midnight; not after start means the band runs past midnight
    unit_rate: float  # p/kWh

    @classmethod
    def from_option(cls, raw: Mapping[str, Any]) -> TimeRate:
        """Build from a stored time band."""
        return cls(clock_minutes(raw[TR_FROM]), clock_minutes(raw[TR_TO]), float(raw[TR_RATE]))

    def covers(self, minute: int) -> bool:
        """Whether the band includes this minute of the day."""
        if self.start < self.end:
            return self.start <= minute < self.end
        return minute >= self.start or minute < self.end


@dataclass(frozen=True, slots=True)
class OctopusTariff:
    """An Octopus product's prices in one region, for example Agile Outgoing in London (C)."""

    product: str
    region: str


@dataclass(frozen=True, slots=True)
class Prices:
    """Prices of one day, in pence incl. VAT."""

    standing_charge: float  # p/day
    unit_rate: float  # p/kWh; with time rates, for the hours no band covers
    source: str  # "override" or "api"
    time_rates: tuple[TimeRate, ...] = ()
    # Octopus Agile: half-hour start (UTC) -> p/kWh. A half hour without a price earns nothing.
    half_hourly: Mapping[datetime, float] | None = None

    @property
    def varies(self) -> bool:
        """Whether the rate changes during the day, so each half hour is priced on its own."""
        return bool(self.time_rates) or self.half_hourly is not None

    def rate_at(self, when: datetime) -> float:
        """The unit rate at a moment (UK clock time decides the band)."""
        if self.half_hourly is not None:
            slot = when.astimezone(UTC).replace(minute=when.minute // 30 * 30, second=0, microsecond=0)
            return self.half_hourly.get(slot, 0.0)
        if not self.time_rates:
            return self.unit_rate
        local = when.astimezone(TARIFF_TZ)
        minute = local.hour * 60 + local.minute
        for band in self.time_rates:
            if band.covers(minute):
                return band.unit_rate
        return self.unit_rate


@dataclass(frozen=True, slots=True)
class TariffOverride:
    """Prices the user entered for a fuel from ``start`` (to ``end``, both inclusive)."""

    fuel: str
    start: date
    end: date | None
    standing_charge: float
    unit_rate: float
    time_rates: tuple[TimeRate, ...] = ()
    octopus: OctopusTariff | None = None

    @classmethod
    def from_option(cls, raw: Mapping[str, Any]) -> TariffOverride:
        """Build from the stored option dict."""
        end = raw.get(OV_END)
        octopus = raw.get(OV_OCTOPUS)
        return cls(
            fuel=raw[OV_FUEL],
            start=date.fromisoformat(raw[OV_START]),
            end=date.fromisoformat(end) if end else None,
            standing_charge=float(raw[OV_STANDING]),
            unit_rate=float(raw[OV_RATE]),
            time_rates=tuple(TimeRate.from_option(t) for t in raw.get(OV_TIMES) or ()),
            octopus=OctopusTariff(octopus[OC_PRODUCT], octopus[OC_REGION]) if octopus else None,
        )


def overrides_for(options_overrides: Iterable[Mapping[str, Any]], fuel: str) -> list[TariffOverride]:
    """The overrides of one fuel, sorted by start date."""
    items = [TariffOverride.from_option(o) for o in options_overrides if o.get(OV_FUEL) == fuel]
    return sorted(items, key=lambda o: o.start)


def fingerprint(overrides: Iterable[TariffOverride], glow_cost: bool = False) -> str:
    """Stable hash of how a fuel is priced; a change triggers a full cost rebuild.

    ``glow_cost`` (Glow's half-hourly cost is used) is left out when False, so costs written
    before it existed are rebuilt once where Glow has a cost resource, and only there.
    """
    payload: list[Any] = []
    for o in sorted(overrides, key=lambda o: o.start):
        item: list[Any] = [
            o.start.isoformat(),
            o.end.isoformat() if o.end else None,
            o.standing_charge,
            o.unit_rate,
        ]
        if o.time_rates:  # left out without them, so older overrides keep their fingerprint
            item.append([[t.start, t.end, t.unit_rate] for t in o.time_rates])
        if o.octopus:
            item.append(["octopus", o.octopus.product, o.octopus.region])
        payload.append(item)
    if glow_cost:
        payload.append("glow-half-hourly-cost")
    return hashlib.sha256(json.dumps(payload).encode()).hexdigest()[:16]


class TariffResolver:
    """Prices for any UK day of one fuel.

    * The override with the latest start on or before the day applies, unless the day is
      after that override's end date.
    * Otherwise Glow's tariff applies: the API tariff seen on or before that day (the
      integration records each change), or the earliest one recorded for older days.
    * Without either, the day has no prices (no cost is added for it).
    """

    def __init__(
        self,
        overrides: list[TariffOverride],
        api_history: Iterable[tuple[str, float, float]],
        octopus_rates: Mapping[OctopusTariff, Mapping[datetime, float]] | None = None,
    ) -> None:
        self._octopus_rates = octopus_rates or {}
        self._overrides = sorted(overrides, key=lambda o: o.start)
        self._history = sorted(
            ((date.fromisoformat(d), sc, rate) for d, sc, rate in api_history),
            key=lambda h: h[0],
        )

    @property
    def has_any(self) -> bool:
        """Whether any prices are known at all."""
        return bool(self._overrides or self._history)

    def override_for(self, day: date) -> TariffOverride | None:
        """The override that prices a UK local date, if any."""
        current = None
        for override in self._overrides:
            if override.start <= day:
                current = override
            else:
                break
        if current is not None and (current.end is None or day <= current.end):
            return current
        return None

    def for_day(self, day: date) -> Prices | None:
        """Prices for a UK local date."""
        current = self.override_for(day)
        if current is not None:
            if current.octopus is not None:
                rates = self._octopus_rates.get(current.octopus, {})
                return Prices(current.standing_charge, current.unit_rate, "override", half_hourly=rates)
            return Prices(current.standing_charge, current.unit_rate, "override", current.time_rates)
        if not self._history:
            return None
        chosen = self._history[0]
        for item in self._history:
            if item[0] <= day:
                chosen = item
            else:
                break
        return Prices(chosen[1], chosen[2], "api")


def _same(entry: list[Any], standing_charge: float, unit_rate: float) -> bool:
    return abs(entry[1] - standing_charge) < 1e-9 and abs(entry[2] - unit_rate) < 1e-9


def record_api_tariff(
    history: list[list[Any]], today: date, standing_charge: float, unit_rate: float
) -> None:
    """Keep Glow's tariff as one entry per day it changed: the last one seen that day.

    A split tariff switches rates during the day; the day's earlier entry is replaced, and
    dropped when the day ends where the previous day did.
    """
    if history and history[-1][0] == today.isoformat():
        history.pop()
    if not (history and _same(history[-1], standing_charge, unit_rate)):
        history.append([today.isoformat(), standing_charge, unit_rate])


def _tariff_key(standing_charge: float, unit_rate: float) -> str:
    return f"{round(standing_charge, 6):g}|{round(unit_rate, 6):g}"


def note_tariff_seen(
    seen: dict[str, str],
    history: list[list[Any]],
    today: date,
    standing_charge: float,
    unit_rate: float,
) -> bool:
    """Remember a tariff Glow returned; True if it is news (not seen in the last 7 days).

    The first tariff ever seen is not news. Before ``seen`` existed, the newest entry of the
    history stands in for it.
    """
    if not seen and history:
        seen[_tariff_key(history[-1][1], history[-1][2])] = today.isoformat()
    oldest = (today - TARIFF_SEEN_FOR).isoformat()
    for key in [k for k, day in seen.items() if day < oldest]:
        del seen[key]
    key = _tariff_key(standing_charge, unit_rate)
    news = bool(history) and key not in seen
    seen[key] = today.isoformat()
    return news
