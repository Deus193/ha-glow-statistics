"""Config and options flows for Glow Statistics.

Every setting is on the Glow Statistics page (``panel.py``); Configure links to it.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

import voluptuous as vol
from homeassistant.config_entries import (
    ConfigEntry,
    ConfigFlow,
    ConfigFlowResult,
    OptionsFlowWithReload,
)
from homeassistant.const import CONF_PASSWORD, CONF_USERNAME
from homeassistant.core import callback
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.selector import (
    BooleanSelector,
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)

from .api import GlowAuthError, GlowClient, GlowError
from .const import (
    CONF_SHOW_PANEL,
    DEFAULT_SHOW_PANEL,
    DOMAIN,
    FUELS,
    NAME,
    PANEL_URL_PATH,
)

CREDENTIALS_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_USERNAME): TextSelector(
            TextSelectorConfig(type=TextSelectorType.EMAIL, autocomplete="username")
        ),
        vol.Required(CONF_PASSWORD): TextSelector(
            TextSelectorConfig(type=TextSelectorType.PASSWORD, autocomplete="current-password")
        ),
    }
)


async def validate_login(hass, username: str, password: str) -> tuple[str, dict[str, str]]:
    """Log in and check the account has meters; returns (unique id, errors)."""
    client = GlowClient(async_get_clientsession(hass), username, password)
    try:
        await client.authenticate()
        resources = await client.get_resources()
    except GlowAuthError:
        return "", {"base": "invalid_auth"}
    except GlowError:
        return "", {"base": "cannot_connect"}
    if not any(r.classifier in {f.classifier for f in FUELS} for r in resources):
        return "", {"base": "no_meters"}
    return (client.account_id or username).lower(), {}


class GlowStatisticsConfigFlow(ConfigFlow, domain=DOMAIN):
    """Ask for the Glow / Bright app login."""

    VERSION = 1

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Credentials step."""
        errors: dict[str, str] = {}
        if user_input is not None:
            unique_id, errors = await validate_login(
                self.hass, user_input[CONF_USERNAME], user_input[CONF_PASSWORD]
            )
            if not errors:
                await self.async_set_unique_id(unique_id)
                self._abort_if_unique_id_configured()
                return self.async_create_entry(title=f"{NAME} ({user_input[CONF_USERNAME]})", data=user_input)
        return self.async_show_form(
            step_id="user",
            data_schema=self.add_suggested_values_to_schema(CREDENTIALS_SCHEMA, user_input),
            errors=errors,
        )

    async def async_step_reauth(self, entry_data: Mapping[str, Any]) -> ConfigFlowResult:
        """Start re-authentication."""
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Ask for the new password."""
        entry = self._get_reauth_entry()
        errors: dict[str, str] = {}
        if user_input is not None:
            unique_id, errors = await validate_login(
                self.hass, entry.data[CONF_USERNAME], user_input[CONF_PASSWORD]
            )
            if not errors:
                await self.async_set_unique_id(unique_id)
                self._abort_if_unique_id_mismatch(reason="wrong_account")
                return self.async_update_reload_and_abort(
                    entry, data_updates={CONF_PASSWORD: user_input[CONF_PASSWORD]}
                )
        return self.async_show_form(
            step_id="reauth_confirm",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_PASSWORD): TextSelector(
                        TextSelectorConfig(type=TextSelectorType.PASSWORD, autocomplete="current-password")
                    )
                }
            ),
            description_placeholders={"username": entry.data[CONF_USERNAME]},
            errors=errors,
        )

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> GlowStatisticsOptionsFlow:
        """Options flow."""
        return GlowStatisticsOptionsFlow()


class GlowStatisticsOptionsFlow(OptionsFlowWithReload):
    """Configure: the settings live on the Glow Statistics page; here only its sidebar switch."""

    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Link to the page, and the switch that brings a hidden page back."""
        if user_input is not None:
            return self.async_create_entry(
                data={**self.config_entry.options, CONF_SHOW_PANEL: bool(user_input[CONF_SHOW_PANEL])}
            )
        shown = bool(self.config_entry.options.get(CONF_SHOW_PANEL, DEFAULT_SHOW_PANEL))
        return self.async_show_form(
            step_id="init",
            data_schema=vol.Schema({vol.Required(CONF_SHOW_PANEL, default=shown): BooleanSelector()}),
            description_placeholders={"page_url": f"/{PANEL_URL_PATH}"},
        )
