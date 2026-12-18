"""Split (time-of-use) tariffs: costs follow Glow's half-hourly cost, as in the Bright app.

Issue #2: 36p/kWh from 06:00 to midnight and 8.5p/kWh from midnight to 06:00. Glow's tariff
endpoint only gives the rate in force when it is asked, so pricing a whole day at one rate
charged the night at the day rate.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta

import pytest
from homeassistant.core import HomeAssistant
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.glow_statistics.api import GlowTariff
from custom_components.glow_statistics.const import DOMAIN, TARIFF_TZ

from .conftest import ELEC, FakeGlow, utc
from .test_statistics import E_COST, changes, hourly, refresh_today, settle, setup_integration, uk_day_total

ELEC_COST = "res-elec-cost"
DAY_RATE = 36.0
NIGHT_RATE = 8.5
STANDING = 50.0
# A UK day of 0.25 kWh per half hour: 12 night and 36 day half hours.
DAY_PENCE = 12 * 0.25 * NIGHT_RATE + 36 * 0.25 * DAY_RATE  # 349.5p


def uk_rate(slot: datetime) -> float:
    return NIGHT_RATE if slot.astimezone(TARIFF_TZ).hour < 6 else DAY_RATE


def glow_costs(fake: FakeGlow, start: datetime, end: datetime) -> None:
    """Glow's half-hourly cost (pence) for the electricity readings in [start, end)."""
    fake.slots[ELEC_COST] = fake.slots.get(ELEC_COST, {})
    for slot, kwh in fake.slots[ELEC].items():
        if start <= slot < end:
            fake.slots[ELEC_COST][slot] = kwh * uk_rate(slot)


@pytest.fixture
def split(summer_data: FakeGlow) -> FakeGlow:
    """Summer data on a split tariff; Glow's tariff endpoint is asked by day, so says 36p."""
    summer_data.tariffs[ELEC] = GlowTariff(unit_rate=DAY_RATE, standing_charge=STANDING)
    glow_costs(summer_data, utc(2026, 6, 1), utc(2026, 7, 16))
    return summer_data


async def test_costs_follow_glow(hass: HomeAssistant, split, config_entry) -> None:
    await setup_integration(hass, config_entry)
    cost = await hourly(hass, E_COST)
    # Midnight to 06:00 UK is 23:00 to 05:00 UTC in summer.
    assert changes(cost)[utc(2026, 7, 14, 0)] == pytest.approx(0.5 * NIGHT_RATE / 100)
    assert changes(cost)[utc(2026, 7, 14, 12)] == pytest.approx(0.5 * DAY_RATE / 100)
    assert uk_day_total(cost, date(2026, 7, 14)) == pytest.approx((DAY_PENCE + STANDING) / 100)
    assert uk_day_total(cost, date(2026, 6, 10)) == pytest.approx((DAY_PENCE + STANDING) / 100)
    assert ELEC_COST in {rid for rid, _, _ in split.reading_calls}


async def test_glow_cost_not_there_yet(hass: HomeAssistant, split, config_entry) -> None:
    """A half hour Glow hasn't priced (missing, or 0 with usage) uses its tariff instead."""
    del split.slots[ELEC_COST][utc(2026, 7, 13, 0)]
    split.slots[ELEC_COST][utc(2026, 7, 13, 1)] = 0.0
    await setup_integration(hass, config_entry)
    night = 0.25 * NIGHT_RATE
    expected = DAY_PENCE - 2 * night + 2 * 0.25 * DAY_RATE + STANDING
    assert uk_day_total(await hourly(hass, E_COST), date(2026, 7, 13)) == pytest.approx(expected / 100)


async def test_overrides_still_win(hass: HomeAssistant, split) -> None:
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id="acc-1",
        data={"username": "me@example.com", "password": "secret"},
        options={
            "tariff_overrides": [
                {
                    "fuel": "electricity",
                    "start": "2026-07-10",
                    "end": "2026-07-12",
                    "standing_charge": 40.0,
                    "unit_rate": 20.0,
                }
            ]
        },
    )
    await setup_integration(hass, entry)
    cost = await hourly(hass, E_COST)
    assert uk_day_total(cost, date(2026, 7, 11)) == pytest.approx((12 * 20.0 + 40.0) / 100)
    assert uk_day_total(cost, date(2026, 7, 14)) == pytest.approx((DAY_PENCE + STANDING) / 100)


async def test_cost_today(hass: HomeAssistant, split, config_entry) -> None:
    """Today so far: 23:00 to 09:00 UTC is 12 night and 8 day half hours."""
    await setup_integration(hass, config_entry)
    state = hass.states.get("sensor.glow_statistics_electricity_cost_today")
    expected = 12 * 0.25 * NIGHT_RATE + 8 * 0.25 * DAY_RATE + STANDING
    assert float(state.state) == pytest.approx(expected / 100)
    # Asked at night, Glow's tariff says 8.5p: today's cost must not change.
    split.tariffs[ELEC] = GlowTariff(unit_rate=NIGHT_RATE, standing_charge=STANDING)
    await refresh_today(hass, "electricity", "unit_rate")
    assert float(hass.states.get(state.entity_id).state) == pytest.approx(expected / 100)


async def test_upgrade_reprices_history(hass: HomeAssistant, split, config_entry) -> None:
    """Costs written at one rate a day are worked out again from Glow's cost, once."""
    split.resources = [r for r in split.resources if not r.classifier.endswith(".cost")]
    await setup_integration(hass, config_entry)
    flat = (12 * DAY_RATE + STANDING) / 100
    assert uk_day_total(await hourly(hass, E_COST), date(2026, 6, 10)) == pytest.approx(flat)

    split.resources = FakeGlow().resources
    assert await hass.config_entries.async_reload(config_entry.entry_id)
    await settle(hass)
    cost = await hourly(hass, E_COST)
    assert uk_day_total(cost, date(2026, 6, 10)) == pytest.approx((DAY_PENCE + STANDING) / 100)
    assert uk_day_total(cost, date(2026, 7, 14)) == pytest.approx((DAY_PENCE + STANDING) / 100)

    calls = len(split.reading_calls)
    await config_entry.runtime_data.async_refresh()
    await settle(hass)
    # The next check only asks for the look-back window again.
    assert len([c for c in split.reading_calls[calls:] if c[0] == ELEC_COST]) == 1


async def test_rate_changes_within_a_day_are_not_news(
    hass: HomeAssistant, split, freezer, config_entry
) -> None:
    """Glow's tariff says 8.5p at night and 36p by day: one log line, one entry a day."""
    await setup_integration(hass, config_entry)
    coordinator = config_entry.runtime_data
    for when, rate in [
        ("2026-07-16 00:30:00+00:00", NIGHT_RATE),
        ("2026-07-16 07:30:00+00:00", DAY_RATE),
        ("2026-07-17 00:30:00+00:00", NIGHT_RATE),
        ("2026-07-17 07:30:00+00:00", DAY_RATE),
        ("2026-07-18 00:30:00+00:00", NIGHT_RATE),
    ]:
        freezer.move_to(when)
        split.tariffs[ELEC] = GlowTariff(unit_rate=rate, standing_charge=STANDING)
        await coordinator.async_refresh()
    changed = [
        line["message"]
        for line in coordinator.activity.newest_first()
        if line["message"].startswith("Glow's electricity tariff")
    ]
    assert changed == ["Glow's electricity tariff changed to 8.5p/kWh and 50p a day."]
    history = (await coordinator.async_stored())["tariff_history"][E_COST]
    days = [entry[0] for entry in history]
    assert len(days) == len(set(days))

    # A real price change is still reported.
    freezer.tick(timedelta(hours=8))
    split.tariffs[ELEC] = GlowTariff(unit_rate=38.0, standing_charge=STANDING)
    await coordinator.async_refresh()
    assert "Glow's electricity tariff changed to 38p/kWh and 50p a day." in [
        line["message"] for line in coordinator.activity.newest_first()[:3]
    ]
