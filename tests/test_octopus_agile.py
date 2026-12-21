"""Export priced by Octopus Agile Outgoing: half-hourly prices read from Octopus by region."""

from __future__ import annotations

import re
from datetime import date, datetime, timedelta
from unittest.mock import patch

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from custom_components.glow_statistics.octopus import AGILE_OUTGOING, OctopusClient, OctopusError, tariff_url
from custom_components.glow_statistics.settings import SettingsError, check_override

from .conftest import utc
from .test_export_override import X_EARNINGS, entry_with, exporting  # noqa: F401
from .test_panel import messages, overview
from .test_statistics import hourly, settle, setup_integration, uk_day_total

URL = tariff_url(AGILE_OUTGOING, "C")
AGILE = {
    "fuel": "export",
    "start": "2026-07-01",
    "end": None,
    "standing_charge": 0.0,
    "unit_rate": 0.0,
    "octopus": {"product": AGILE_OUTGOING, "region": "C"},
}


def price(slot: datetime) -> float:
    """A made-up Agile price: 10p plus the UTC hour, so every hour differs."""
    return 10.0 + slot.hour


def results(start: datetime, end: datetime) -> list[dict]:
    out = []
    slot = start
    while slot < end:
        out.append(
            {
                "value_exc_vat": price(slot),
                "value_inc_vat": price(slot),
                "valid_from": slot.strftime("%Y-%m-%dT%H:%M:%SZ"),
                "valid_to": (slot + timedelta(minutes=30)).strftime("%Y-%m-%dT%H:%M:%SZ"),
                "payment_method": None,
            }
        )
        slot += timedelta(minutes=30)
    return list(reversed(out))  # newest first, as Octopus sends them


async def test_reads_pages_and_keeps_what_it_read(hass: HomeAssistant, aioclient_mock) -> None:
    start, end = utc(2026, 7, 1), utc(2026, 7, 2)
    page1, page2 = results(start, end)[:30], results(start, end)[30:]
    aioclient_mock.get(
        re.compile(re.escape(URL) + r"\?page=2.*"), json={"count": 48, "next": None, "results": page2}
    )
    aioclient_mock.get(
        re.compile(re.escape(URL) + r"\?period_from.*"),
        json={"count": 48, "next": f"{URL}?page=2&page_size=1500", "results": page1},
    )
    client = OctopusClient(async_get_clientsession(hass), page_pause=0)
    rates = await client.async_rates(AGILE_OUTGOING, "C", start, end)
    assert len(rates) == 48
    assert rates[utc(2026, 7, 1, 13, 30)] == 23.0
    assert aioclient_mock.call_count == 2
    # Past prices don't change: asked again, nothing is read.
    assert await client.async_rates(AGILE_OUTGOING, "C", start, end) == rates
    assert aioclient_mock.call_count == 2


async def test_incomplete_pagination_does_not_cache_prices(hass: HomeAssistant, aioclient_mock) -> None:
    """Reaching the page limit must not mark the rest of the history as absent."""
    start, end = utc(2026, 7, 1), utc(2026, 7, 2)
    page1, page2 = results(start, end)[:30], results(start, end)[30:]
    aioclient_mock.get(
        re.compile(re.escape(URL) + r"\?period_from.*"),
        json={"count": 48, "next": f"{URL}?page=2&page_size=1500", "results": page1},
    )
    aioclient_mock.get(
        re.compile(re.escape(URL) + r"\?page=2.*"), json={"count": 48, "next": None, "results": page2}
    )
    client = OctopusClient(async_get_clientsession(hass), page_pause=0)
    with (
        patch("custom_components.glow_statistics.octopus.MAX_PAGES", 1),
        pytest.raises(OctopusError, match="pagination limit"),
    ):
        await client.async_rates(AGILE_OUTGOING, "C", start, end)
    assert client.cached(AGILE_OUTGOING, "C") == {}
    assert aioclient_mock.call_count == 1

    # A retry reads both pages, including the older slots that must not be marked absent.
    # Finishing on precisely the last allowed page is still a successful read.
    with patch("custom_components.glow_statistics.octopus.MAX_PAGES", 2):
        rates = await client.async_rates(AGILE_OUTGOING, "C", start, end)
    assert rates == {
        utc(2026, 7, 1) + timedelta(minutes=30 * i): price(utc(2026, 7, 1) + timedelta(minutes=30 * i))
        for i in range(48)
    }
    assert aioclient_mock.call_count == 3


async def test_errors(hass: HomeAssistant, aioclient_mock) -> None:
    client = OctopusClient(async_get_clientsession(hass), page_pause=0)
    aioclient_mock.get(re.compile(re.escape(tariff_url(AGILE_OUTGOING, "B")) + ".*"), status=404)
    with pytest.raises(OctopusError, match="no AGILE-OUTGOING-19-05-13 prices for region B"):
        await client.async_rates(AGILE_OUTGOING, "B", utc(2026, 7, 1), utc(2026, 7, 2))
    aioclient_mock.get(
        re.compile(re.escape(URL) + ".*"),
        json={"next": "https://elsewhere.example/v1/page2", "results": []},
    )
    with pytest.raises(OctopusError, match="another host"):
        await client.async_rates(AGILE_OUTGOING, "C", utc(2026, 7, 1), utc(2026, 7, 2))
    with pytest.raises(OctopusError):
        tariff_url(AGILE_OUTGOING, "I")  # there is no region I
    with pytest.raises(OctopusError):
        tariff_url("../x", "C")


def test_settings() -> None:
    cleaned = check_override({**AGILE, "unit_rate": "", "octopus": {"region": "c"}}, [])
    assert cleaned == AGILE
    for change, message in (
        (
            {"fuel": "electricity", "standing_charge": 50},
            "Octopus Agile Outgoing prices are for export only.",
        ),
        ({"octopus": {"region": "Z"}}, "Choose your Octopus region (London is C)."),
        ({"octopus": {"region": "C", "product": "agile outgoing!"}}, "That isn't an Octopus product code"),
        (
            {"time_rates": [{"from": "16:00", "to": "19:00", "unit_rate": 30}]},
            "Agile Outgoing has a price for every half hour, so it takes no time bands.",
        ),
    ):
        with pytest.raises(SettingsError, match=re.escape(message)):
            check_override({**AGILE, **change}, [])


def fake_octopus(calls: list, fail: list | None = None):
    """Stands in for reading Octopus: made-up prices, or an error while ``fail`` holds one."""

    async def read(self, product, region, start, end):
        calls.append((product, region, start, end))
        if fail:
            raise OctopusError(fail[0])
        slot, out = start, {}
        while slot < end:
            out[slot] = price(slot)
            slot += timedelta(minutes=30)
        return out

    return patch("custom_components.glow_statistics.octopus.OctopusClient._read", read)


async def test_earnings_follow_agile(hass: HomeAssistant, exporting, hass_ws_client) -> None:  # noqa: F811
    calls: list = []
    with fake_octopus(calls):
        await setup_integration(hass, entry_with(AGILE))
        earnings = await hourly(hass, X_EARNINGS)
        day = date(2026, 7, 14)  # 13 Jul 23:00 to 14 Jul 23:00 UTC
        slots = [utc(2026, 7, 13, 23) + timedelta(minutes=30 * k) for k in range(48)]
        assert uk_day_total(earnings, day) == pytest.approx(sum(0.1 * price(s) for s in slots) / 100)
        assert uk_day_total(earnings, date(2026, 6, 20)) == 0  # before the override
        # Only from the override's first day (UK midnight), in region C.
        assert (AGILE_OUTGOING, "C", utc(2026, 6, 30, 23)) in [c[:3] for c in calls]

        # Today to 09:00 UTC; the rate now is 10:00-10:30 UTC's.
        today = sum(0.1 * price(utc(2026, 7, 14, 23) + timedelta(minutes=30 * k)) for k in range(20))
        state = hass.states.get("sensor.glow_statistics_electricity_export_earnings_today")
        assert float(state.state) == pytest.approx(today / 100)
        rate = hass.states.get("sensor.glow_statistics_electricity_export_rate")
        assert float(rate.state) == pytest.approx(price(utc(2026, 7, 15, 10)) / 100)

        export = {m["key"]: m for m in (await overview(hass, hass_ws_client))["meters"]}["electricity_export"]
        assert export["octopus"] == {"product": AGILE_OUTGOING, "region": "C", "region_name": "London"}


async def test_earnings_wait_for_octopus(hass: HomeAssistant, exporting) -> None:  # noqa: F811
    calls: list = []
    fail = ["Couldn't reach Octopus: timeout"]
    entry = entry_with(AGILE)
    with fake_octopus(calls, fail):
        await setup_integration(hass, entry)
        assert await hourly(hass, X_EARNINGS) == {}
        assert any(
            m.startswith("Couldn't get Octopus prices for electricity export") for m in messages(entry)
        )
        fail.clear()
        await entry.runtime_data.async_refresh()
        await settle(hass)
        assert uk_day_total(await hourly(hass, X_EARNINGS), date(2026, 7, 14)) > 0
