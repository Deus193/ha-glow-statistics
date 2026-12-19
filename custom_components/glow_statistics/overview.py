"""What the Overview of the Glow Statistics page shows, worked out on the server.

The last 30 days' and yesterday's use and cost come from the integration's own long-term
statistics, added up by UK day. The 30 days are full UK days ending yesterday. Today's figures and the prices now are the integration's sensors, which the page reads
straight from Home Assistant's states, so they update as soon as the sensors do.
"""

from __future__ import annotations

from collections import defaultdict
from datetime import UTC, date, datetime, timedelta
from typing import Any

from homeassistant.components.recorder import get_instance
from homeassistant.components.recorder.statistics import statistics_during_period
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util

from .const import CONF_OVERRIDES, DOMAIN, TARIFF_TZ
from .coordinator import GlowConfigEntry, GlowCoordinator, Stream, current_consents
from .octopus import REGIONS
from .tariffs import TariffResolver, overrides_for

PERIOD_DAYS = 30  # the Overview's totals: the 30 full UK days up to yesterday
COMPARE_DAYS = 7  # yesterday is compared with the daily average of the days before it
QUIET_DAYS = 3  # a meter this long without readings shows a note instead of its figures
SUBTITLES = {
    "electricity": "bought from the grid",
    "gas": "gas used",
    "electricity_export": "sold to the grid",
}
SENSOR_KEYS = ("consumption_today", "cost_today", "unit_rate", "standing_charge", "last_reading")


def uk_midnight(day: date) -> datetime:
    """Start of a UK day, in UTC."""
    return datetime.combine(day, datetime.min.time(), TARIFF_TZ).astimezone(UTC)


def _hhmm(minutes: int) -> str:
    return f"{minutes // 60:02d}:{minutes % 60:02d}"


def _iso(when: datetime | None) -> str | None:
    return when.isoformat() if when else None


def _entities(hass: HomeAssistant, entry: GlowConfigEntry, stream: Stream) -> dict[str, str]:
    """The stream's enabled sensors, by kind."""
    registry = er.async_get(hass)
    found: dict[str, str] = {}
    for key in SENSOR_KEYS:
        entity_id = registry.async_get_entity_id("sensor", DOMAIN, f"{entry.unique_id}_{stream.key}_{key}")
        reg = registry.async_get(entity_id) if entity_id else None
        if entity_id and reg is not None and not reg.disabled:
            found[key] = entity_id
    return found


async def _daily(
    hass: HomeAssistant, ids: list[str], first: date, last: date
) -> dict[str, dict[date, float]]:
    """Hourly changes added up by UK day, for the UK days ``first`` to ``last``."""
    if not ids:
        return {}
    rows = await get_instance(hass).async_add_executor_job(
        statistics_during_period,
        hass,
        uk_midnight(first),
        uk_midnight(last + timedelta(days=1)),
        set(ids),
        "hour",
        None,
        {"change"},
    )
    out: dict[str, dict[date, float]] = {}
    for statistic_id, items in rows.items():
        days: dict[date, float] = defaultdict(float)
        for row in items:
            if row.get("change") is None:
                continue
            day = datetime.fromtimestamp(row["start"], UTC).astimezone(TARIFF_TZ).date()
            days[day] += row["change"]
        out[statistic_id] = dict(days)
    return out


def _meter(
    coordinator: GlowCoordinator,
    stream: Stream,
    entities: dict[str, str],
    daily: dict[str, dict[date, float]],
    yesterday: date,
    now: datetime,
) -> dict[str, Any]:
    data = coordinator.data.streams.get(stream.key) if coordinator.data else None
    failed = coordinator.data.failed.get(stream.key) if coordinator.data else None
    latest = data.last_reading if data else None
    usage = daily.get(stream.energy_id, {})
    costs = daily.get(stream.cost_id, {}) if stream.cost_id else {}
    before = [usage[d] for k in range(1, COMPARE_DAYS + 1) if (d := yesterday - timedelta(days=k)) in usage]
    first = yesterday - timedelta(days=PERIOD_DAYS - 1)
    period = [first + timedelta(days=k) for k in range(PERIOD_DAYS)]
    used_days = [d for d in period if d in usage]
    cost_days = [d for d in period if d in costs]
    overrides = overrides_for(
        coordinator.config_entry.options.get(CONF_OVERRIDES, []), stream.fuel.tariff_fuel or ""
    )
    today = yesterday + timedelta(days=1)
    resolver = TariffResolver(overrides, [])
    prices_today = resolver.for_day(today)
    override_today = prices_today is not None
    octopus = override.octopus if (override := resolver.override_for(today)) else None
    if latest is None:
        state = "waiting"
    elif now - latest > timedelta(days=QUIET_DAYS):
        state = "quiet"
    elif failed:
        state = "failed"
    else:
        state = "arriving"
    return {
        "key": stream.key,
        "title": stream.title,
        "subtitle": SUBTITLES.get(stream.fuel.key, ""),
        "kind": "export" if stream.fuel.export else stream.fuel.key,
        "entities": entities,
        "latest": _iso(latest),
        "state": state,
        "failed": failed,
        "missing_half_hours": data.missing_half_hours if data else None,
        "yesterday": {
            "day": yesterday.isoformat(),
            "kwh": round(usage[yesterday], 3) if yesterday in usage else None,
            "cost": round(costs[yesterday], 2) if yesterday in costs else None,
            # The day is complete once the newest reading reaches the end of it.
            "complete": latest is not None and latest >= uk_midnight(today),
        },
        "last_30_days": {
            "first": first.isoformat(),
            "last": yesterday.isoformat(),
            "kwh": round(sum(usage[d] for d in used_days), 3) if used_days else None,
            "cost": round(sum(costs[d] for d in cost_days), 2) if cost_days else None,
            # Days with readings; fewer than 30 when the history is shorter or readings stopped.
            "days": len(used_days),
        },
        "week_before_kwh": round(sum(before) / len(before), 3) if len(before) == COMPARE_DAYS else None,
        "price_source": "override"
        if override_today
        else ("glow" if stream.cost_id and stream.fuel.glow_tariff else None),
        # Today's override's Octopus Agile tariff, if it follows one.
        "octopus": {
            "product": octopus.product,
            "region": octopus.region,
            "region_name": REGIONS.get(octopus.region, octopus.region),
        }
        if octopus
        else None,
        # Today's override's time-of-day rates (UK clock time); its unit rate covers the rest.
        "time_rates": [
            {"from": _hhmm(t.start), "to": _hhmm(t.end), "unit_rate": t.unit_rate}
            for t in (prices_today.time_rates if prices_today else ())
        ],
    }


def _connection(coordinator: GlowCoordinator, now: datetime) -> dict[str, Any]:
    error = coordinator.last_error
    permissions = [
        {"fuel": fuel, "verified": consent.verified, "valid_until": _iso(consent.valid_until)}
        for fuel, consent in sorted(current_consents(coordinator.consents, now).items())
    ]
    return {
        "busy": coordinator.busy,
        "auth_failed": coordinator.auth_failed,
        "last_attempt": _iso(coordinator.last_attempt),
        "last_success": _iso(coordinator.last_success),
        "last_error": {"when": error[0].isoformat(), "message": error[1]} if error else None,
        "next_check": _iso(coordinator.next_check),
        "interval_minutes": int(coordinator.update_interval.total_seconds() // 60)
        if coordinator.update_interval
        else None,
        "sign_in_until": _iso(coordinator.client.token_expires),
        "permissions": permissions,
        "permissions_checked": _iso(coordinator.consents_checked),
    }


async def async_overview(hass: HomeAssistant, entry: GlowConfigEntry) -> dict[str, Any]:
    """Everything the Overview tab shows for the (single) config entry."""
    coordinator = entry.runtime_data
    now = dt_util.utcnow()
    yesterday = now.astimezone(TARIFF_TZ).date() - timedelta(days=1)
    ids = [i for s in coordinator.streams for i in (s.energy_id, s.cost_id) if i]
    daily = await _daily(hass, ids, yesterday - timedelta(days=max(PERIOD_DAYS - 1, COMPARE_DAYS)), yesterday)
    meters = [
        _meter(coordinator, stream, _entities(hass, entry, stream), daily, yesterday, now)
        for stream in coordinator.streams
    ]
    return {
        "loaded": True,
        "now": now.isoformat(),
        "time_zone": str(TARIFF_TZ),
        "meters": meters,
        "connection": _connection(coordinator, now),
        "activity": coordinator.activity.newest_first(),
    }
