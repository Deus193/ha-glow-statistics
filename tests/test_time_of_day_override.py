"""Electricity overrides with time-of-day rates: each half hour priced by the band it falls in.

The tariff here is the one from issue #2, entered as an override: 8.5p/kWh from 00:00 to 06:00
UK time and 36p/kWh at other times, plus a 20p/kWh band from 12:00 to 13:00.
"""

from __future__ import annotations

import re
from datetime import date

import pytest
from homeassistant.core import HomeAssistant
from pytest_homeassistant_custom_component.common import MockConfigEntry, async_fire_time_changed

from custom_components.glow_statistics.const import DOMAIN
from custom_components.glow_statistics.settings import SettingsError, check_override
from custom_components.glow_statistics.statistics import HALF_HOUR, hourly_costs
from custom_components.glow_statistics.tariffs import (
    Prices,
    TariffOverride,
    TariffResolver,
    TimeRate,
    fingerprint,
)

from .conftest import utc
from .test_statistics import E_COST, hourly, settle, setup_integration, uk_day_total

STANDING = 50.0
OTHER_RATE = 36.0
BANDS = [
    {"from": "00:00", "to": "06:00", "unit_rate": 8.5},
    {"from": "12:00", "to": "13:00", "unit_rate": 20.0},
]
OVERRIDE = {
    "fuel": "electricity",
    "start": "2026-06-01",
    "end": None,
    "standing_charge": STANDING,
    "unit_rate": OTHER_RATE,
    "time_rates": BANDS,
}
# A UK day at 0.25 kWh a half hour: 12 night, 2 lunchtime and 34 other half hours.
DAY_PENCE = 0.25 * (12 * 8.5 + 2 * 20.0 + 34 * OTHER_RATE)
RATE_ENTITY = "sensor.glow_statistics_electricity_unit_rate"
COST_TODAY = "sensor.glow_statistics_electricity_cost_today"


def test_bands_by_uk_clock_time() -> None:
    prices = TariffResolver([TariffOverride.from_option(OVERRIDE)], []).for_day(date(2026, 7, 14))
    assert prices is not None
    assert prices.time_rates == (TimeRate(0, 360, 8.5), TimeRate(720, 780, 20.0))
    # British summer time: UK midnight is 23:00 UTC.
    assert prices.rate_at(utc(2026, 7, 13, 23)) == 8.5
    assert prices.rate_at(utc(2026, 7, 14, 4, 30)) == 8.5
    assert prices.rate_at(utc(2026, 7, 14, 5)) == OTHER_RATE
    assert prices.rate_at(utc(2026, 7, 14, 11)) == 20.0
    assert prices.rate_at(utc(2026, 7, 14, 12)) == OTHER_RATE
    # In winter UK time is UTC.
    assert prices.rate_at(utc(2026, 12, 14, 5, 30)) == 8.5
    assert prices.rate_at(utc(2026, 12, 14, 6)) == OTHER_RATE


def test_band_past_midnight() -> None:
    band = TimeRate(23 * 60 + 30, 5 * 60 + 30, 9.0)
    assert band.covers(23 * 60 + 30)
    assert band.covers(0)
    assert band.covers(5 * 60)
    assert not band.covers(5 * 60 + 30)
    assert not band.covers(12 * 60)
    to_midnight = TimeRate(22 * 60, 0, 9.0)
    assert to_midnight.covers(23 * 60 + 30)
    assert not to_midnight.covers(0)


def test_hourly_costs_by_band() -> None:
    resolver = TariffResolver([TariffOverride.from_option(OVERRIDE)], [])
    start, end = utc(2026, 7, 13, 23), utc(2026, 7, 14, 22)  # the UK day of 14 July
    slots = {}
    t = start
    while t <= end + HALF_HOUR:
        slots[t] = 0.25
        t += HALF_HOUR
    kwh = {h: 0.5 for h in slots if h.minute == 0}
    costs = hourly_costs(kwh, start, end, resolver, kwh_slots=slots)
    assert sum(costs.values()) == pytest.approx((DAY_PENCE + STANDING) / 100)
    assert costs[utc(2026, 7, 14, 11)] == pytest.approx(0.5 * 20.0 / 100)
    # Without the half hours, each hour's kWh is split evenly between its two halves.
    half_band = Prices(0, 36.0, "override", (TimeRate(30, 60, 10.0),))
    resolver = TariffResolver([], [])
    resolver.for_day = lambda day: half_band  # type: ignore[method-assign]
    costs = hourly_costs({utc(2026, 12, 14, 0): 1.0}, utc(2026, 12, 14, 0), utc(2026, 12, 14, 0), resolver)
    assert costs[utc(2026, 12, 14, 0)] == pytest.approx((0.5 * 36.0 + 0.5 * 10.0) / 100)


def test_fingerprint() -> None:
    plain = {k: v for k, v in OVERRIDE.items() if k != "time_rates"}
    # An override saved before time rates existed keeps its fingerprint (no cost rebuild).
    assert fingerprint([TariffOverride.from_option(plain)]) == fingerprint(
        [
            TariffOverride(
                fuel="electricity", start=date(2026, 6, 1), end=None, standing_charge=50.0, unit_rate=36.0
            )
        ]
    )
    assert fingerprint([TariffOverride.from_option(plain)]) != fingerprint(
        [TariffOverride.from_option(OVERRIDE)]
    )


def test_check_override() -> None:
    cleaned = check_override(
        {
            **OVERRIDE,
            "time_rates": [
                {"from": "12:00", "to": "13:00", "unit_rate": "20"},
                {"from": "0:00", "to": "06:00", "unit_rate": 8.5},
            ],
        },
        [],
    )
    assert cleaned["time_rates"] == BANDS
    plain = check_override({**OVERRIDE, "time_rates": []}, [])
    assert "time_rates" not in plain
    past_midnight = check_override(
        {**OVERRIDE, "time_rates": [{"from": "23:30", "to": "05:30", "unit_rate": 9}]}, []
    )
    assert past_midnight["time_rates"] == [{"from": "23:30", "to": "05:30", "unit_rate": 9.0}]


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"fuel": "gas"}, "Time-of-day rates are for electricity and export only."),
        (
            {"time_rates": [{"from": "00:15", "to": "06:00", "unit_rate": 8.5}]},
            "The start of time band 1 must be a time on the hour or half hour, like 00:30.",
        ),
        (
            {"time_rates": [{"from": "06:00", "to": "06:00", "unit_rate": 8.5}]},
            "Time band 1 starts and ends at 06:00.",
        ),
        (
            {
                "time_rates": [
                    {"from": "00:00", "to": "06:00", "unit_rate": 8.5},
                    {"from": "23:00", "to": "01:00", "unit_rate": 9},
                ]
            },
            "Time bands 1 and 2 both include 00:00.",
        ),
        (
            {"time_rates": [{"from": "00:00", "to": "06:00", "unit_rate": -1}]},
            "The unit rate of time band 1 must be from 0 to 1000 pence.",
        ),
        (
            {"time_rates": [{"from": f"{h:02d}:00", "to": f"{h:02d}:30", "unit_rate": 1} for h in range(7)]},
            "An override can have at most 6 time bands.",
        ),
    ],
)
def test_bad_time_rates(change, message) -> None:
    with pytest.raises(SettingsError, match=re.escape(message)):
        check_override({**OVERRIDE, **change}, [])


@pytest.fixture
def entry() -> MockConfigEntry:
    return MockConfigEntry(
        domain=DOMAIN,
        unique_id="acc-1",
        data={"username": "me@example.com", "password": "secret"},
        options={"tariff_overrides": [OVERRIDE]},
    )


async def test_history_today_and_rate_now(hass: HomeAssistant, summer_data, entry, freezer) -> None:
    await setup_integration(hass, entry)
    cost = await hourly(hass, E_COST)
    assert uk_day_total(cost, date(2026, 7, 14)) == pytest.approx((DAY_PENCE + STANDING) / 100)
    assert uk_day_total(cost, date(2026, 6, 10)) == pytest.approx((DAY_PENCE + STANDING) / 100)

    # Today to 09:00 UTC (10:00 UK): 12 night and 8 other half hours.
    today = 0.25 * (12 * 8.5 + 8 * OTHER_RATE) + STANDING
    assert float(hass.states.get(COST_TODAY).state) == pytest.approx(today / 100)

    # 11:20 UK: the other-times rate; at 12:00 UK the lunchtime band starts, at 13:00 it ends.
    assert float(hass.states.get(RATE_ENTITY).state) == pytest.approx(0.36)
    for when, rate in (
        (utc(2026, 7, 15, 11), 0.20),
        (utc(2026, 7, 15, 11, 30), 0.20),
        (utc(2026, 7, 15, 12), 0.36),
    ):
        freezer.move_to(when)
        async_fire_time_changed(hass, when)
        await settle(hass)
        assert float(hass.states.get(RATE_ENTITY).state) == pytest.approx(rate), when


async def test_saved_and_shown_on_the_page(
    hass: HomeAssistant, summer_data, config_entry, hass_ws_client
) -> None:
    await setup_integration(hass, config_entry)
    client = await hass_ws_client(hass)
    options = {
        "scan_interval": 60,
        "lookback_days": 10,
        "backfill_days": 1830,
        "show_panel": True,
        "tariff_overrides": [{**OVERRIDE, "standing_charge": "50", "time_rates": list(reversed(BANDS))}],
    }
    await client.send_json_auto_id({"type": "glow_statistics/save_settings", "options": options})
    response = await client.receive_json()
    assert response["success"], response
    await settle(hass)
    assert config_entry.options["tariff_overrides"] == [OVERRIDE]

    await client.send_json_auto_id({"type": "glow_statistics/overview"})
    meters = {m["key"]: m for m in (await client.receive_json())["result"]["meters"]}
    assert meters["electricity"]["price_source"] == "override"
    assert meters["electricity"]["time_rates"] == BANDS
    assert meters["gas"]["time_rates"] == []
    cost = await hourly(hass, E_COST)
    assert uk_day_total(cost, date(2026, 7, 14)) == pytest.approx((DAY_PENCE + STANDING) / 100)
