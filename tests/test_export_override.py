"""Export priced by the user's export overrides: an earnings statistic and sensors.

Glow has no export tariff, so export is priced only once an export override exists. The fake
export meter sends 0.1 kWh every half hour.
"""

from __future__ import annotations

from datetime import date

import pytest
from homeassistant.components.energy.data import async_get_manager
from homeassistant.components.energy.validate import async_validate
from homeassistant.components.recorder.statistics import async_list_statistic_ids
from homeassistant.core import HomeAssistant
from homeassistant.setup import async_setup_component
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.glow_statistics.api import GlowResource, GlowTariff
from custom_components.glow_statistics.const import DOMAIN
from custom_components.glow_statistics.settings import check_override

from .conftest import EXPORT, FakeGlow, utc
from .test_panel import overview
from .test_statistics import E_COST, E_ID, hourly, setup_integration, uk_day_total

X_ID = "glow_statistics:electricity_export"
X_EARNINGS = "glow_statistics:electricity_export_compensation"
EXPORT_RATE = 15.0
OVERRIDE = {
    "fuel": "export",
    "start": "2026-07-01",
    "end": None,
    "standing_charge": 0.0,
    "unit_rate": EXPORT_RATE,
}


@pytest.fixture
def exporting(summer_data: FakeGlow) -> FakeGlow:
    """Summer data plus an export meter; Glow's tariff for it must never be used."""
    summer_data.resources.append(GlowResource(EXPORT, "electricity.export", "export", "kWh", "ve-1", "Home"))
    summer_data.fill(EXPORT, utc(2026, 6, 1), utc(2026, 7, 15, 9), 0.1)
    summer_data.tariffs[EXPORT] = GlowTariff(unit_rate=99.0, standing_charge=99.0)
    return summer_data


def entry_with(*overrides: dict) -> MockConfigEntry:
    return MockConfigEntry(
        domain=DOMAIN,
        unique_id="acc-1",
        data={"username": "me@example.com", "password": "secret"},
        options={"tariff_overrides": list(overrides)},
    )


async def test_not_priced_without_an_override(
    hass: HomeAssistant, exporting, config_entry, hass_ws_client
) -> None:
    await setup_integration(hass, config_entry)
    listed = {s["statistic_id"] for s in await async_list_statistic_ids(hass)}
    assert X_ID in listed
    assert X_EARNINGS not in listed
    assert hass.states.get("sensor.glow_statistics_electricity_export_today") is not None
    assert hass.states.get("sensor.glow_statistics_electricity_export_earnings_today") is None
    meters = {m["key"]: m for m in (await overview(hass, hass_ws_client))["meters"]}
    assert meters["electricity_export"]["kind"] == "export"
    assert meters["electricity_export"]["last_30_days"]["cost"] is None
    assert meters["electricity_export"]["price_source"] is None


async def test_earnings(hass: HomeAssistant, exporting, hass_ws_client) -> None:
    entry = entry_with(OVERRIDE)
    await setup_integration(hass, entry)

    earnings = await hourly(hass, X_EARNINGS)
    # 48 half hours of 0.1 kWh at 15p; nothing before the override starts, and no standing charge.
    assert uk_day_total(earnings, date(2026, 7, 14)) == pytest.approx(48 * 0.1 * EXPORT_RATE / 100)
    assert uk_day_total(earnings, date(2026, 6, 20)) == 0
    # Electricity bought is still priced from Glow.
    assert uk_day_total(await hourly(hass, E_COST), date(2026, 7, 14)) == pytest.approx(3.44)

    # Today to 09:00 UTC: 20 half hours.
    state = hass.states.get("sensor.glow_statistics_electricity_export_earnings_today")
    assert float(state.state) == pytest.approx(20 * 0.1 * EXPORT_RATE / 100)
    assert state.attributes["device_class"] == "monetary"
    assert float(hass.states.get("sensor.glow_statistics_electricity_export_rate").state) == pytest.approx(
        0.15
    )
    assert hass.states.get("sensor.glow_statistics_electricity_export_standing_charge") is None

    meters = {m["key"]: m for m in (await overview(hass, hass_ws_client))["meters"]}
    export = meters["electricity_export"]
    assert export["price_source"] == "override"
    # 1 to 14 July of the 30 days are priced.
    assert export["last_30_days"]["cost"] == pytest.approx(14 * 48 * 0.1 * EXPORT_RATE / 100)
    assert export["yesterday"]["cost"] == pytest.approx(0.72)


async def test_export_bands(hass: HomeAssistant, exporting) -> None:
    """A time-of-day export tariff: 30p from 16:00 to 19:00 UK time."""
    entry = entry_with({**OVERRIDE, "time_rates": [{"from": "16:00", "to": "19:00", "unit_rate": 30.0}]})
    await setup_integration(hass, entry)
    earnings = await hourly(hass, X_EARNINGS)
    expected = (42 * 0.1 * EXPORT_RATE + 6 * 0.1 * 30.0) / 100
    assert uk_day_total(earnings, date(2026, 7, 14)) == pytest.approx(expected)


async def test_energy_dashboard_accepts_earnings(recorder_mock, hass: HomeAssistant, exporting) -> None:
    hass.config.currency = "GBP"
    await setup_integration(hass, entry_with(OVERRIDE))
    listed = {s["statistic_id"]: s for s in await async_list_statistic_ids(hass)}
    assert listed[X_EARNINGS]["statistics_unit_of_measurement"] == "GBP"
    assert listed[X_EARNINGS]["name"] == "Glow electricity export earnings"

    assert await async_setup_component(hass, "energy", {})
    manager = await async_get_manager(hass)
    await manager.async_update(
        {
            "energy_sources": [
                {
                    "type": "grid",
                    "stat_energy_from": E_ID,
                    "stat_energy_to": X_ID,
                    "stat_cost": E_COST,
                    "stat_compensation": X_EARNINGS,
                    "entity_energy_price": None,
                    "number_energy_price": None,
                    "entity_energy_price_export": None,
                    "number_energy_price_export": None,
                    "cost_adjustment_day": 0,
                }
            ]
        }
    )
    result = (await async_validate(hass)).as_dict()
    assert result["energy_sources"] == [[]]


def test_export_overrides_have_no_standing_charge() -> None:
    cleaned = check_override({**OVERRIDE, "standing_charge": "12"}, [])
    assert cleaned["standing_charge"] == 0.0
    cleaned = check_override({k: v for k, v in OVERRIDE.items() if k != "standing_charge"}, [])
    assert cleaned == OVERRIDE
