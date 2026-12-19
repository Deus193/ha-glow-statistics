"""The integration's options, as the Glow Statistics page checks and saves them."""

from __future__ import annotations

import math
import re
from collections.abc import Mapping
from datetime import date
from typing import Any

from .const import (
    BACKFILL_DAYS_RANGE,
    CONF_BACKFILL_DAYS,
    CONF_LOOKBACK_DAYS,
    CONF_OVERRIDES,
    CONF_SCAN_INTERVAL,
    CONF_SHOW_PANEL,
    DEFAULT_BACKFILL_DAYS,
    DEFAULT_LOOKBACK_DAYS,
    DEFAULT_SCAN_INTERVAL,
    DEFAULT_SHOW_PANEL,
    LOOKBACK_DAYS_RANGE,
    PRICE_RANGE,
    SCAN_INTERVAL_RANGE,
    TARIFF_FUELS,
)
from .octopus import AGILE_OUTGOING, PRODUCT_CODE, REGIONS
from .tariffs import (
    OC_PRODUCT,
    OC_REGION,
    OV_END,
    OV_FUEL,
    OV_OCTOPUS,
    OV_RATE,
    OV_STANDING,
    OV_START,
    OV_TIMES,
    TR_FROM,
    TR_RATE,
    TR_TO,
)

MAX_TIME_RATES = 6  # time bands per override
_CLOCK = re.compile(r"(\d{1,2}):(\d{2})")

NUMBERS: dict[str, tuple[tuple[int, int], int, str]] = {
    CONF_SCAN_INTERVAL: (SCAN_INTERVAL_RANGE, DEFAULT_SCAN_INTERVAL, "The refresh interval"),
    CONF_LOOKBACK_DAYS: (LOOKBACK_DAYS_RANGE, DEFAULT_LOOKBACK_DAYS, "The look-back window"),
    CONF_BACKFILL_DAYS: (BACKFILL_DAYS_RANGE, DEFAULT_BACKFILL_DAYS, "The backfill limit"),
}


class SettingsError(ValueError):
    """A setting that cannot be saved.

    ``field`` names the option (or override field), ``key`` is a short error code
    and the message is shown on the Glow page.
    """

    def __init__(self, field: str, key: str, message: str) -> None:
        super().__init__(message)
        self.field = field
        self.key = key


def current_options(options: Mapping[str, Any]) -> dict[str, Any]:
    """Every option with its default filled in."""
    out: dict[str, Any] = {key: options.get(key, default) for key, (_, default, _) in NUMBERS.items()}
    out[CONF_SHOW_PANEL] = bool(options.get(CONF_SHOW_PANEL, DEFAULT_SHOW_PANEL))
    out[CONF_OVERRIDES] = [dict(o) for o in options.get(CONF_OVERRIDES, [])]
    return out


def _whole_number(field: str, value: Any) -> int:
    (low, high), _, label = NUMBERS[field]
    try:
        number = float(value)
    except (TypeError, ValueError):
        raise SettingsError(field, "invalid_number", f"{label} must be a number.") from None
    if not math.isfinite(number) or number != int(number) or not low <= number <= high:
        raise SettingsError(field, "out_of_range", f"{label} must be a whole number from {low} to {high}.")
    return int(number)


def _price(field: str, value: Any, label: str) -> float:
    low, high = PRICE_RANGE
    try:
        number = float(value)
    except (TypeError, ValueError):
        raise SettingsError(field, "invalid_number", f"The {label} must be a number of pence.") from None
    if not math.isfinite(number) or not low <= number <= high:
        raise SettingsError(field, "out_of_range", f"The {label} must be from {low} to {high} pence.")
    return number


def _date(field: str, value: Any, label: str) -> date:
    try:
        return date.fromisoformat(str(value))
    except ValueError:
        raise SettingsError(field, "invalid_date", f"The {label} must be a date.") from None


def _clock(field: str, value: Any, label: str) -> int:
    """Minutes after midnight of a time on the hour or half hour."""
    match = _CLOCK.fullmatch(str(value or "").strip())
    if not match or int(match[1]) > 23 or match[2] not in ("00", "30"):
        raise SettingsError(
            field, "invalid_time", f"The {label} must be a time on the hour or half hour, like 00:30."
        )
    return int(match[1]) * 60 + int(match[2])


def _hhmm(minutes: int) -> str:
    return f"{minutes // 60:02d}:{minutes % 60:02d}"


def _time_rates(fuel: str, raw: Any) -> list[dict[str, Any]]:
    """An override's time-of-day rates, cleaned up and sorted by start."""
    if not raw:
        return []
    if fuel == "gas":
        raise SettingsError(
            OV_TIMES, "time_rates_gas", "Time-of-day rates are for electricity and export only."
        )
    if not isinstance(raw, list) or not all(isinstance(band, Mapping) for band in raw):
        raise SettingsError(OV_TIMES, "invalid_time_rates", "The time-of-day rates could not be read.")
    if len(raw) > MAX_TIME_RATES:
        raise SettingsError(
            OV_TIMES, "too_many_time_rates", f"An override can have at most {MAX_TIME_RATES} time bands."
        )
    bands: list[tuple[int, int, float]] = []
    taken: dict[int, int] = {}  # half hour of the day -> the band (1-based) that has it
    for number, band in enumerate(raw, 1):
        start = _clock(OV_TIMES, band.get(TR_FROM), f"start of time band {number}")
        end = _clock(OV_TIMES, band.get(TR_TO), f"end of time band {number}")
        if start == end:
            raise SettingsError(
                OV_TIMES, "empty_time_rate", f"Time band {number} starts and ends at {_hhmm(start)}."
            )
        half = start // 30
        while half != end // 30:
            if half in taken:
                raise SettingsError(
                    OV_TIMES,
                    "overlapping_time_rates",
                    f"Time bands {taken[half]} and {number} both include {_hhmm(half * 30)}.",
                )
            taken[half] = number
            half = (half + 1) % 48
        bands.append((start, end, _price(OV_TIMES, band.get(TR_RATE), f"unit rate of time band {number}")))
    return [{TR_FROM: _hhmm(a), TR_TO: _hhmm(b), TR_RATE: rate} for a, b, rate in sorted(bands)]


def check_override(raw: Mapping[str, Any], others: list[Mapping[str, Any]]) -> dict[str, Any]:
    """One tariff override, cleaned up; ``others`` are the overrides already kept."""
    fuel = raw.get(OV_FUEL)
    if fuel not in TARIFF_FUELS:
        raise SettingsError(OV_FUEL, "invalid_fuel", "Choose electricity, gas or export.")
    start = _date(OV_START, raw.get(OV_START), "first day")
    end = _date(OV_END, raw[OV_END], "last day") if raw.get(OV_END) else None
    if end is not None and end < start:
        raise SettingsError(OV_END, "end_before_start", "The last day is before the first day.")
    if any(o[OV_FUEL] == fuel and o[OV_START] == start.isoformat() for o in others):
        raise SettingsError(
            OV_START,
            "duplicate_start",
            f"There is already a {fuel} override starting on {start.isoformat()}.",
        )
    octopus = _octopus(fuel, raw.get(OV_OCTOPUS), raw.get(OV_TIMES))
    out = {
        OV_FUEL: fuel,
        OV_START: start.isoformat(),
        OV_END: end.isoformat() if end else None,
        # Export earns per kWh only: it has no standing charge.
        OV_STANDING: 0.0
        if fuel == "export"
        else _price(OV_STANDING, raw.get(OV_STANDING), "standing charge"),
        # Agile prices come from Octopus, half hour by half hour.
        OV_RATE: 0.0
        if octopus
        else _price(OV_RATE, raw.get(OV_RATE), "export rate" if fuel == "export" else "unit rate"),
    }
    # Stored only when there are some, so overrides without them stay as they were.
    if time_rates := _time_rates(fuel, raw.get(OV_TIMES)):
        out[OV_TIMES] = time_rates
    if octopus:
        out[OV_OCTOPUS] = octopus
    return out


def _octopus(fuel: str, raw: Any, time_rates: Any) -> dict[str, str] | None:
    """An export override's Octopus Agile tariff (product and region), cleaned up."""
    if not raw:
        return None
    if fuel != "export":
        raise SettingsError(
            OV_OCTOPUS, "octopus_not_export", "Octopus Agile Outgoing prices are for export only."
        )
    if not isinstance(raw, Mapping):
        raise SettingsError(OV_OCTOPUS, "invalid_octopus", "The Octopus tariff could not be read.")
    if time_rates:
        raise SettingsError(
            OV_TIMES,
            "octopus_time_rates",
            "Agile Outgoing has a price for every half hour, so it takes no time bands.",
        )
    product = str(raw.get(OC_PRODUCT) or AGILE_OUTGOING).strip().upper()
    region = str(raw.get(OC_REGION) or "").strip().upper()
    if not PRODUCT_CODE.fullmatch(product):
        raise SettingsError(
            OV_OCTOPUS, "invalid_product", f"That isn't an Octopus product code, like {AGILE_OUTGOING}."
        )
    if region not in REGIONS:
        raise SettingsError(OV_OCTOPUS, "invalid_region", "Choose your Octopus region (London is C).")
    return {OC_PRODUCT: product, OC_REGION: region}


def sorted_overrides(overrides: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Overrides in the order they are stored and listed: by fuel, then first day."""
    return sorted(overrides, key=lambda o: (o[OV_FUEL], o[OV_START]))


def check_options(raw: Mapping[str, Any]) -> dict[str, Any]:
    """All options, cleaned up, or a ``SettingsError`` for the first one that is wrong."""
    out: dict[str, Any] = {field: _whole_number(field, raw.get(field)) for field in NUMBERS}
    out[CONF_SHOW_PANEL] = bool(raw.get(CONF_SHOW_PANEL, DEFAULT_SHOW_PANEL))
    overrides: list[dict[str, Any]] = []
    for item in raw.get(CONF_OVERRIDES) or []:
        if not isinstance(item, Mapping):
            raise SettingsError(CONF_OVERRIDES, "invalid_override", "A tariff override could not be read.")
        overrides.append(check_override(item, overrides))
    out[CONF_OVERRIDES] = sorted_overrides(overrides)
    return out
