"""The Glow Statistics page: sidebar, Overview, connection to Hildebrand Glow, activity log, settings."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from homeassistant.components import frontend
from homeassistant.config_entries import ConfigEntryDisabler, ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.glow_statistics.api import GlowConsent, GlowTariff
from custom_components.glow_statistics.coordinator import missing_half_hours
from custom_components.glow_statistics.panel import PANEL_URL_PATH, STATIC_URL

from .conftest import ELEC, GAS, NOW, utc
from .test_statistics import settle, setup_integration


def panel(hass: HomeAssistant):
    return hass.data.get(frontend.DATA_PANELS, {}).get(PANEL_URL_PATH)


def messages(entry: MockConfigEntry) -> list[str]:
    return [line["message"] for line in entry.runtime_data.activity.newest_first()]


async def overview(hass: HomeAssistant, hass_ws_client, token=None) -> dict:
    client = await (hass_ws_client(hass, token) if token else hass_ws_client(hass))
    await client.send_json_auto_id({"type": "glow_statistics/overview"})
    response = await client.receive_json()
    assert response["success"], response
    return response["result"]


# ------------------------------------------------------------------ sidebar


async def test_page_is_in_the_sidebar(hass: HomeAssistant, summer_data, config_entry) -> None:
    """The page is added with a versioned script address and stays through a reload."""
    await setup_integration(hass, config_entry)
    page = panel(hass)
    assert page is not None
    assert page.sidebar_title == "Glow Statistics"
    assert page.require_admin is False
    custom = page.config["_panel_custom"]
    assert custom["name"] == "glow-statistics-panel"
    assert custom["module_url"].startswith(f"{STATIC_URL}?v=")

    # Saving settings reloads the integration; the page that saved them stays.
    assert await hass.config_entries.async_reload(config_entry.entry_id)
    await settle(hass)
    assert panel(hass) is not None


async def test_page_can_be_hidden(hass: HomeAssistant, summer_data, config_entry) -> None:
    await setup_integration(hass, config_entry)
    hass.config_entries.async_update_entry(config_entry, options={"show_panel": False})
    assert await hass.config_entries.async_reload(config_entry.entry_id)
    await settle(hass)
    assert panel(hass) is None
    hass.config_entries.async_update_entry(config_entry, options={"show_panel": True})
    assert await hass.config_entries.async_reload(config_entry.entry_id)
    await settle(hass)
    assert panel(hass) is not None


async def test_page_goes_when_disabled_or_removed(hass: HomeAssistant, summer_data, config_entry) -> None:
    await setup_integration(hass, config_entry)
    await hass.config_entries.async_set_disabled_by(config_entry.entry_id, ConfigEntryDisabler.USER)
    await settle(hass)
    assert panel(hass) is None
    await hass.config_entries.async_set_disabled_by(config_entry.entry_id, None)
    await settle(hass)
    assert panel(hass) is not None
    await hass.config_entries.async_remove(config_entry.entry_id)
    await settle(hass)
    assert panel(hass) is None


async def test_a_dashboard_at_the_same_address_is_left_alone(
    hass: HomeAssistant, summer_data, config_entry
) -> None:
    frontend.async_register_built_in_panel(
        hass, "lovelace", sidebar_title="My dashboard", frontend_url_path=PANEL_URL_PATH
    )
    await setup_integration(hass, config_entry)
    assert panel(hass).sidebar_title == "My dashboard"
    hass.config_entries.async_update_entry(config_entry, options={"show_panel": False})
    assert await hass.config_entries.async_reload(config_entry.entry_id)
    await settle(hass)
    assert panel(hass).sidebar_title == "My dashboard"


# ----------------------------------------------------------------- overview


async def test_overview(hass: HomeAssistant, summer_data, config_entry, hass_ws_client) -> None:
    """Yesterday by UK day, compared with the week before, and the connection to Hildebrand Glow."""
    summer_data.token_expires = utc(2026, 7, 22, 10)
    await setup_integration(hass, config_entry)
    result = await overview(hass, hass_ws_client)
    assert result["loaded"] is True
    assert result["can_edit"] is True
    meters = {m["key"]: m for m in result["meters"]}
    assert list(meters) == ["electricity", "gas"]

    elec = meters["electricity"]
    assert elec["title"] == "Electricity"
    assert elec["kind"] == "electricity"
    assert elec["latest"] == "2026-07-15T09:00:00+00:00"
    assert elec["state"] == "arriving"
    assert elec["missing_half_hours"] == 0
    # 14 July (UK): 24 hours at 0.5 kWh, priced at 24.5p/kWh plus 50p standing charge.
    assert elec["yesterday"] == {"day": "2026-07-14", "kwh": 12.0, "cost": 3.44, "complete": True}
    assert elec["week_before_kwh"] == 12.0
    # The 30 full UK days up to yesterday, every one with readings.
    assert elec["last_30_days"] == {
        "first": "2026-06-15",
        "last": "2026-07-14",
        "kwh": 360.0,
        "cost": 103.2,
        "days": 30,
    }
    assert elec["price_source"] == "glow"
    assert set(elec["entities"]) == {
        "consumption_today",
        "cost_today",
        "unit_rate",
        "standing_charge",
        "last_reading",
    }
    assert meters["gas"]["yesterday"] == {"day": "2026-07-14", "kwh": 48.0, "cost": 3.18, "complete": True}
    assert meters["gas"]["last_30_days"]["kwh"] == 1440.0
    assert meters["gas"]["last_30_days"]["cost"] == pytest.approx(95.4)

    connection = result["connection"]
    assert connection["last_success"] is not None
    assert connection["last_error"] is None
    assert connection["auth_failed"] is False
    assert connection["sign_in_until"] == "2026-07-22T10:00:00+00:00"
    assert connection["interval_minutes"] == 60
    assert (
        connection["next_check"]
        == (datetime.fromisoformat(connection["last_attempt"]) + timedelta(hours=1)).isoformat()
    )
    assert connection["permissions"] == [
        {"fuel": "electricity", "verified": True, "valid_until": "2027-11-14T23:59:59+00:00"},
        {"fuel": "gas", "verified": True, "valid_until": "2027-11-14T23:59:59+00:00"},
    ]
    # Newest first.
    assert [line["message"] for line in result["activity"]] == [
        "Imported the gas history: 1 Jun 2026 to 10:00 on 15 Jul.",
        "Imported the electricity history: 1 Jun 2026 to 10:00 on 15 Jul.",
        "Started: logged in to Bright and found electricity and gas.",
    ]


@pytest.fixture
def july(freezer) -> None:
    """The summer test date, set before the websocket client logs in."""
    freezer.move_to(NOW)


async def test_overview_partial_day_and_override(
    hass: HomeAssistant, fake_glow, july, config_entry, hass_ws_client
) -> None:
    """Yesterday is still arriving; no comparison without a full week; an override prices today."""
    fake_glow.fill(ELEC, utc(2026, 7, 13), utc(2026, 7, 14, 12), 0.25)
    fake_glow.slots[ELEC].pop(utc(2026, 7, 14, 10))
    config_entry.add_to_hass(hass)
    hass.config_entries.async_update_entry(
        config_entry,
        options={
            "tariff_overrides": [
                {
                    "fuel": "electricity",
                    "start": "2026-07-01",
                    "end": None,
                    "standing_charge": 40.0,
                    "unit_rate": 20.0,
                }
            ]
        },
    )
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await settle(hass)
    result = await overview(hass, hass_ws_client)
    elec = next(m for m in result["meters"] if m["key"] == "electricity")
    assert elec["yesterday"]["complete"] is False
    assert elec["yesterday"]["kwh"] == 6.25
    assert elec["week_before_kwh"] is None
    # Readings start on 13 July (01:00 UK), so the 30 days hold two days of readings.
    assert elec["last_30_days"]["days"] == 2
    assert elec["last_30_days"]["kwh"] == 17.75
    assert elec["price_source"] == "override"
    assert elec["missing_half_hours"] == 1
    gas = next(m for m in result["meters"] if m["key"] == "gas")
    assert gas["state"] == "waiting"
    assert gas["latest"] is None
    assert gas["last_30_days"] == {
        "first": "2026-06-15",
        "last": "2026-07-14",
        "kwh": None,
        "cost": None,
        "days": 0,
    }


async def test_overview_when_not_running(
    hass: HomeAssistant, fake_glow, config_entry, hass_ws_client
) -> None:
    fake_glow.connection_error = True
    config_entry.add_to_hass(hass)
    await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()
    assert config_entry.state is ConfigEntryState.SETUP_RETRY
    # The page is there to say why.
    assert panel(hass) is not None
    result = await overview(hass, hass_ws_client)
    assert result["loaded"] is False
    assert result["state"] == "setup_retry"
    assert "down" in result["reason"]


def test_missing_half_hours() -> None:
    end = utc(2026, 7, 15, 12)
    slots = {end - timedelta(minutes=30 * k): 0.1 for k in range(1, 49)}
    assert missing_half_hours(slots, end) == 0
    del slots[end - timedelta(hours=3)]
    del slots[end - timedelta(hours=20)]
    assert missing_half_hours(slots, end) == 2
    assert missing_half_hours({}, end) == 48


# --------------------------------------------------------------- activity


async def test_activity_log(hass: HomeAssistant, summer_data, freezer, config_entry) -> None:
    """Plain-English lines; a repeat counts up; failures, quiet meters and tariff changes."""
    await setup_integration(hass, config_entry)
    coordinator = config_entry.runtime_data
    await coordinator.async_refresh()
    await coordinator.async_refresh()
    newest = coordinator.activity.newest_first()[0]
    assert newest["message"] == "Checked Glow: nothing new. Newest reading 10:00 on 15 Jul."
    assert newest["count"] == 2

    summer_data.fill(ELEC, utc(2026, 7, 15, 9), utc(2026, 7, 15, 10), 0.25)
    summer_data.failing_resources.add(GAS)
    await coordinator.async_refresh()
    assert messages(config_entry)[:2] == [
        "New readings saved: electricity up to 11:00 on 15 Jul.",
        "Couldn't get gas data from Glow (TimeoutError). Trying again at the next check.",
    ]
    assert coordinator.last_error[1] == "TimeoutError"
    summer_data.failing_resources.clear()

    # Glow changes the tariff, then nothing arrives for over a day.
    summer_data.tariffs[ELEC] = GlowTariff(unit_rate=26.0, standing_charge=52.0)
    freezer.move_to("2026-07-16 12:00:00+00:00")
    await coordinator.async_refresh()
    await coordinator.async_refresh()
    lines = messages(config_entry)
    assert "Glow's electricity tariff changed to 26p/kWh and 52p a day." in lines
    quiet = [m for m in lines if m.startswith("No new")]
    assert quiet == [
        "No new gas readings since 10:00 on 15 Jul. If this lasts, check that the Bright app shows them.",
        "No new electricity readings since 11:00 on 15 Jul. If this lasts, check that the Bright app shows them.",
    ]


async def test_activity_log_is_kept(hass: HomeAssistant, summer_data, config_entry) -> None:
    await setup_integration(hass, config_entry)
    before = messages(config_entry)
    assert await hass.config_entries.async_reload(config_entry.entry_id)
    await settle(hass)
    after = messages(config_entry)
    assert after[2:] == before
    assert after[:2] == [
        "Checked Glow: nothing new. Newest reading 10:00 on 15 Jul.",
        "Started: logged in to Bright and found electricity and gas.",
    ]


async def test_auth_failure_is_logged(hass: HomeAssistant, summer_data, config_entry) -> None:
    await setup_integration(hass, config_entry)
    summer_data.auth_error = True
    await config_entry.runtime_data.async_refresh()
    coordinator = config_entry.runtime_data
    assert coordinator.auth_failed is True
    assert messages(config_entry)[0].startswith("Bright rejected the saved email or password.")


async def test_permissions_checked_daily_and_warned(
    hass: HomeAssistant, summer_data, freezer, config_entry
) -> None:
    summer_data.consents = [
        GlowConsent("mpan", False, utc(2026, 5, 16)),  # an old record that ran out: ignored
        GlowConsent("mpan", True, utc(2026, 7, 25, 22, 59, 59)),
        GlowConsent("mprn", True, utc(2026, 7, 1)),
    ]
    await setup_integration(hass, config_entry)
    lines = messages(config_entry)
    assert (
        "Glow's permission to read your electricity meter ends on 25 Jul 2026. Renew it in the Bright app."
        in lines
    )
    assert (
        "Glow's permission to read your gas meter ended on 1 Jul 2026. Renew it in the Bright app." in lines
    )
    assert summer_data.consent_calls == 1
    await config_entry.runtime_data.async_refresh()
    assert summer_data.consent_calls == 1
    freezer.tick(timedelta(hours=25))
    await config_entry.runtime_data.async_refresh()
    assert summer_data.consent_calls == 2


# ----------------------------------------------------------------- settings


async def test_settings_need_an_administrator(
    hass: HomeAssistant, summer_data, config_entry, hass_ws_client, hass_read_only_access_token
) -> None:
    await setup_integration(hass, config_entry)
    result = await overview(hass, hass_ws_client, hass_read_only_access_token)
    assert result["can_edit"] is False
    client = await hass_ws_client(hass, hass_read_only_access_token)
    for message in (
        {"type": "glow_statistics/settings"},
        {"type": "glow_statistics/save_settings", "options": {"scan_interval": 30}},
    ):
        await client.send_json_auto_id(message)
        response = await client.receive_json()
        assert not response["success"]
        assert response["error"]["code"] == "unauthorized"
    assert config_entry.options == {}


async def test_settings_are_read_and_saved(
    hass: HomeAssistant, summer_data, config_entry, hass_ws_client
) -> None:
    await setup_integration(hass, config_entry)
    client = await hass_ws_client(hass)
    await client.send_json_auto_id({"type": "glow_statistics/settings"})
    response = await client.receive_json()
    assert response["result"]["options"] == {
        "scan_interval": 60,
        "lookback_days": 10,
        "backfill_days": 1830,
        "show_panel": True,
        "tariff_overrides": [],
    }
    assert response["result"]["limits"]["scan_interval"] == [30, 720]

    options = {
        "scan_interval": "90",
        "lookback_days": 14,
        "backfill_days": 400,
        "show_panel": True,
        "tariff_overrides": [
            {"fuel": "gas", "start": "2026-07-01", "end": "", "standing_charge": "30.5", "unit_rate": 6}
        ],
    }
    await client.send_json_auto_id({"type": "glow_statistics/save_settings", "options": options})
    response = await client.receive_json()
    assert response["success"], response
    assert response["result"]["reloading"] is True
    await settle(hass)
    assert config_entry.options == {
        "scan_interval": 90,
        "lookback_days": 14,
        "backfill_days": 400,
        "show_panel": True,
        "tariff_overrides": [
            {"fuel": "gas", "start": "2026-07-01", "end": None, "standing_charge": 30.5, "unit_rate": 6.0}
        ],
    }
    # The integration restarted with the new interval, and the change is in the log.
    assert config_entry.state is ConfigEntryState.LOADED
    assert config_entry.runtime_data.update_interval == timedelta(minutes=90)
    assert any(
        m.startswith("Settings changed on this page: refresh every 90 min, look back 14 days")
        for m in messages(config_entry)
    )


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"scan_interval": 5}, "The refresh interval must be a whole number from 30 to 720."),
        ({"lookback_days": "x"}, "The look-back window must be a number."),
        (
            {
                "tariff_overrides": [
                    {
                        "fuel": "gas",
                        "start": "2026-07-02",
                        "end": "2026-07-01",
                        "standing_charge": 1,
                        "unit_rate": 1,
                    }
                ]
            },
            "The last day is before the first day.",
        ),
        (
            {
                "tariff_overrides": [
                    {"fuel": "gas", "start": "2026-07-01", "standing_charge": 1, "unit_rate": 1},
                    {"fuel": "gas", "start": "2026-07-01", "standing_charge": 2, "unit_rate": 2},
                ]
            },
            "There is already a gas override starting on 2026-07-01.",
        ),
        (
            {
                "tariff_overrides": [
                    {"fuel": "water", "start": "2026-07-01", "standing_charge": 1, "unit_rate": 1}
                ]
            },
            "Choose electricity, gas or export.",
        ),
    ],
)
async def test_bad_settings_are_refused(
    hass: HomeAssistant, summer_data, config_entry, hass_ws_client, change, message
) -> None:
    await setup_integration(hass, config_entry)
    client = await hass_ws_client(hass)
    options = {"scan_interval": 60, "lookback_days": 10, "backfill_days": 1830, "show_panel": True, **change}
    await client.send_json_auto_id({"type": "glow_statistics/save_settings", "options": options})
    response = await client.receive_json()
    assert not response["success"]
    assert response["error"] == {"code": "invalid_format", "message": message}
    assert config_entry.options == {}


async def test_unchanged_settings_do_not_reload(
    hass: HomeAssistant, summer_data, config_entry, hass_ws_client
) -> None:
    await setup_integration(hass, config_entry)
    coordinator = config_entry.runtime_data
    client = await hass_ws_client(hass)
    options = {"scan_interval": 60, "lookback_days": 10, "backfill_days": 1830, "show_panel": True}
    await client.send_json_auto_id({"type": "glow_statistics/save_settings", "options": options})
    response = await client.receive_json()
    assert response["result"]["reloading"] is False
    await settle(hass)
    assert config_entry.runtime_data is coordinator


def test_uk_time_formats() -> None:
    from custom_components.glow_statistics.activity import uk_date, uk_time

    now = datetime(2026, 12, 18, 12, tzinfo=UTC)
    assert uk_time(datetime(2026, 12, 4, 13, tzinfo=UTC), now) == "13:00 on 4 Dec"
    assert uk_time(datetime(2026, 7, 4, 13, tzinfo=UTC), now) == "14:00 on 4 Jul"
    assert uk_time(datetime(2025, 12, 31, 23, 30, tzinfo=UTC), now) == "23:30 on 31 Dec 2025"
    assert uk_date(datetime(2026, 3, 28, 23, 30, tzinfo=UTC)) == "28 Mar 2026"


# -------------------------------------------------------------- Bright login


async def login(hass: HomeAssistant, hass_ws_client, token=None, password="new-secret", username=None):
    client = await (hass_ws_client(hass, token) if token else hass_ws_client(hass))
    await client.send_json_auto_id(
        {
            "type": "glow_statistics/save_account",
            "username": username or "me@example.com",
            "password": password,
        }
    )
    return await client.receive_json()


async def test_settings_show_the_login_email(
    hass: HomeAssistant, summer_data, config_entry, hass_ws_client
) -> None:
    await setup_integration(hass, config_entry)
    client = await hass_ws_client(hass)
    await client.send_json_auto_id({"type": "glow_statistics/settings"})
    result = (await client.receive_json())["result"]
    assert result["username"] == "me@example.com"
    assert "password" not in str(result)


async def test_login_is_saved_from_the_page(
    hass: HomeAssistant, summer_data, config_entry, hass_ws_client
) -> None:
    """A checked login is saved, and Home Assistant's "log in again" prompt goes away."""
    await setup_integration(hass, config_entry)
    config_entry.async_start_reauth(hass)
    await hass.async_block_till_done()
    assert config_entry.async_get_active_flows(hass, {"reauth"})

    response = await login(hass, hass_ws_client, username=" Me2@example.com ")
    assert response["success"], response
    assert response["result"] == {"username": "Me2@example.com", "reloading": True}
    await settle(hass)
    assert config_entry.data == {"username": "Me2@example.com", "password": "new-secret"}
    assert config_entry.title == "Glow Statistics (Me2@example.com)"
    assert config_entry.state is ConfigEntryState.LOADED
    assert not list(config_entry.async_get_active_flows(hass, {"reauth"}))
    assert "Bright login changed on this page." in messages(config_entry)


async def test_login_fixes_a_failed_start(
    hass: HomeAssistant, summer_data, config_entry, hass_ws_client
) -> None:
    summer_data.auth_error = True
    config_entry.add_to_hass(hass)
    await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()
    assert config_entry.state is ConfigEntryState.SETUP_ERROR
    assert panel(hass) is not None  # the page is there to fix it

    response = await login(hass, hass_ws_client)
    assert response["error"]["code"] == "invalid_auth"
    summer_data.auth_error = False
    response = await login(hass, hass_ws_client)
    assert response["success"], response
    await settle(hass)
    assert config_entry.state is ConfigEntryState.LOADED


@pytest.mark.parametrize(
    ("setup_fake", "code"),
    [
        (lambda fake: setattr(fake, "account_id", "ACC-2"), "wrong_account"),
        (lambda fake: setattr(fake, "resources", []), "no_meters"),
    ],
)
async def test_login_is_refused(
    hass: HomeAssistant, summer_data, config_entry, hass_ws_client, setup_fake, code
) -> None:
    await setup_integration(hass, config_entry)
    setup_fake(summer_data)
    response = await login(hass, hass_ws_client)
    assert response["error"]["code"] == code
    assert config_entry.data == {"username": "me@example.com", "password": "secret"}


async def test_login_needs_an_administrator(
    hass: HomeAssistant, summer_data, config_entry, hass_ws_client, hass_read_only_access_token
) -> None:
    await setup_integration(hass, config_entry)
    response = await login(hass, hass_ws_client, hass_read_only_access_token)
    assert response["error"]["code"] == "unauthorized"
    assert config_entry.data["password"] == "secret"


async def test_devices_link_to_the_page(hass: HomeAssistant, summer_data, config_entry) -> None:
    await setup_integration(hass, config_entry)
    devices = dr.async_entries_for_config_entry(dr.async_get(hass), config_entry.entry_id)
    assert devices
    assert {d.configuration_url for d in devices} == {"homeassistant://glow-statistics"}
    hass.config_entries.async_update_entry(config_entry, options={"show_panel": False})
    assert await hass.config_entries.async_reload(config_entry.entry_id)
    await settle(hass)
    devices = dr.async_entries_for_config_entry(dr.async_get(hass), config_entry.entry_id)
    assert {d.configuration_url for d in devices} == {None}
