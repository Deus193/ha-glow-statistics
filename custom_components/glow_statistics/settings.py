"""The integration's options, checked the same way for the options flow and the Glow page."""

from __future__ import annotations

import math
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
from .tariffs import OV_END, OV_FUEL, OV_RATE, OV_STANDING, OV_START

NUMBERS: dict[str, tuple[tuple[int, int], int, str]] = {
    CONF_SCAN_INTERVAL: (SCAN_INTERVAL_RANGE, DEFAULT_SCAN_INTERVAL, "The refresh interval"),
    CONF_LOOKBACK_DAYS: (LOOKBACK_DAYS_RANGE, DEFAULT_LOOKBACK_DAYS, "The look-back window"),
    CONF_BACKFILL_DAYS: (BACKFILL_DAYS_RANGE, DEFAULT_BACKFILL_DAYS, "The backfill limit"),
}


class SettingsError(ValueError):
    """A setting that cannot be saved.

    ``field`` names the option (or override field), ``key`` is the options flow's error key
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


def check_override(raw: Mapping[str, Any], others: list[Mapping[str, Any]]) -> dict[str, Any]:
    """One tariff override, cleaned up; ``others`` are the overrides already kept."""
    fuel = raw.get(OV_FUEL)
    if fuel not in TARIFF_FUELS:
        raise SettingsError(OV_FUEL, "invalid_fuel", "Choose electricity or gas.")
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
    return {
        OV_FUEL: fuel,
        OV_START: start.isoformat(),
        OV_END: end.isoformat() if end else None,
        OV_STANDING: _price(OV_STANDING, raw.get(OV_STANDING), "standing charge"),
        OV_RATE: _price(OV_RATE, raw.get(OV_RATE), "unit rate"),
    }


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
