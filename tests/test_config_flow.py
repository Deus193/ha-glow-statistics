"""Config, re-auth and options (Configure) flows."""

from __future__ import annotations

import pytest
from homeassistant import config_entries
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.glow_statistics.const import DOMAIN

from .conftest import FakeGlow

CREDS = {"username": "me@example.com", "password": "secret"}


@pytest.fixture(autouse=True)
def no_setup():
    """Do not set the entry up after the flow; these tests are about the forms."""
    from unittest.mock import patch

    with patch("custom_components.glow_statistics.async_setup_entry", return_value=True):
        yield


async def test_user_flow(hass: HomeAssistant, fake_glow: FakeGlow) -> None:
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": config_entries.SOURCE_USER})
    assert result["type"] is FlowResultType.FORM
    result = await hass.config_entries.flow.async_configure(result["flow_id"], CREDS)
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"] == CREDS
    assert result["result"].unique_id == "acc-1"


@pytest.mark.parametrize(
    ("setup", "error"),
    [
        (lambda f: setattr(f, "auth_error", True), "invalid_auth"),
        (lambda f: setattr(f, "connection_error", True), "cannot_connect"),
        (lambda f: setattr(f, "resources", []), "no_meters"),
    ],
)
async def test_user_flow_errors(hass: HomeAssistant, fake_glow: FakeGlow, setup, error) -> None:
    setup(fake_glow)
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": config_entries.SOURCE_USER})
    result = await hass.config_entries.flow.async_configure(result["flow_id"], CREDS)
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": error}
    # Recovers once the problem is gone.
    fake_glow.__init__()
    result = await hass.config_entries.flow.async_configure(result["flow_id"], CREDS)
    assert result["type"] is FlowResultType.CREATE_ENTRY


async def test_single_instance(
    hass: HomeAssistant, fake_glow: FakeGlow, config_entry: MockConfigEntry
) -> None:
    config_entry.add_to_hass(hass)
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": config_entries.SOURCE_USER})
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "single_instance_allowed"


async def test_reauth(hass: HomeAssistant, fake_glow: FakeGlow, config_entry: MockConfigEntry) -> None:
    config_entry.add_to_hass(hass)
    result = await config_entry.start_reauth_flow(hass)
    assert result["step_id"] == "reauth_confirm"
    fake_glow.auth_error = True
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {"password": "wrong"})
    assert result["errors"] == {"base": "invalid_auth"}
    fake_glow.auth_error = False
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {"password": "new"})
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reauth_successful"
    assert config_entry.data["password"] == "new"


async def test_reauth_other_account(
    hass: HomeAssistant, fake_glow: FakeGlow, config_entry: MockConfigEntry
) -> None:
    config_entry.add_to_hass(hass)
    result = await config_entry.start_reauth_flow(hass)
    fake_glow.account_id = "SOMEONE-ELSE"
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {"password": "x"})
    assert result["reason"] == "wrong_account"


async def test_configure_links_to_the_page(hass: HomeAssistant, config_entry: MockConfigEntry) -> None:
    """Configure points to the page, where every setting is, and only switches the page."""
    config_entry.add_to_hass(hass)
    hass.config_entries.async_update_entry(
        config_entry, options={"scan_interval": 90, "tariff_overrides": [{"fuel": "gas"}]}
    )
    result = await hass.config_entries.options.async_init(config_entry.entry_id)
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "init"
    assert result["description_placeholders"] == {"page_url": "/glow-statistics"}
    assert list(result["data_schema"].schema) == ["show_panel"]
    result = await hass.config_entries.options.async_configure(result["flow_id"], {"show_panel": False})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert config_entry.options == {
        "scan_interval": 90,
        "tariff_overrides": [{"fuel": "gas"}],
        "show_panel": False,
    }
