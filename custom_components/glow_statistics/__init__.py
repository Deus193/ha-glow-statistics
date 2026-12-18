"""Glow Statistics: Hildebrand Glow (DCC) half-hourly readings as long-term statistics."""

from __future__ import annotations

import logging

import voluptuous as vol
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import CONF_PASSWORD, CONF_USERNAME, Platform
from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.exceptions import (
    ConfigEntryAuthFailed,
    ConfigEntryNotReady,
    HomeAssistantError,
    ServiceValidationError,
)
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.typing import ConfigType

from .activity import INFO, ActivityLog
from .api import GlowAuthError, GlowClient, GlowError
from .const import ATTR_END_DATE, ATTR_START_DATE, DOMAIN, SERVICE_REIMPORT
from .coordinator import GlowConfigEntry, GlowCoordinator, join_words
from .panel import async_hide_panel, async_register_websocket, async_show_panel, shows_panel

_LOGGER = logging.getLogger(__name__)
PLATFORMS: list[Platform] = [Platform.SENSOR]
CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)

REIMPORT_SCHEMA = vol.Schema({vol.Required(ATTR_START_DATE): cv.date, vol.Optional(ATTR_END_DATE): cv.date})


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Register the re-import service."""

    async def _reimport(call: ServiceCall) -> None:
        entries = [e for e in hass.config_entries.async_entries(DOMAIN) if e.state is ConfigEntryState.LOADED]
        if not entries:
            raise ServiceValidationError(translation_domain=DOMAIN, translation_key="not_loaded")
        for entry in entries:
            try:
                await entry.runtime_data.async_reimport(
                    call.data[ATTR_START_DATE], call.data.get(ATTR_END_DATE)
                )
            except ConfigEntryAuthFailed as err:
                raise HomeAssistantError(str(err)) from err
            except GlowError as err:
                raise HomeAssistantError(f"Glowmarkt API error: {err}") from err

    hass.services.async_register(DOMAIN, SERVICE_REIMPORT, _reimport, schema=REIMPORT_SCHEMA)
    async_register_websocket(hass)
    return True


async def async_setup_entry(hass: HomeAssistant, entry: GlowConfigEntry) -> bool:
    """Log in, find the meters and start the hourly import."""
    # The page goes in first, so it can say what is wrong if logging in fails.
    if shows_panel(entry):
        await async_show_panel(hass)
    else:
        async_hide_panel(hass)
    client = GlowClient(async_get_clientsession(hass), entry.data[CONF_USERNAME], entry.data[CONF_PASSWORD])
    try:
        await client.authenticate()
        resources = await client.get_resources()
    except GlowAuthError as err:
        raise ConfigEntryAuthFailed(str(err)) from err
    except GlowError as err:
        raise ConfigEntryNotReady(str(err)) from err

    coordinator = GlowCoordinator(hass, entry, client, resources)
    await coordinator.activity.async_load()
    if not coordinator.streams:
        _LOGGER.warning("No electricity or gas consumption resources found in this Glow account")
        coordinator.activity.add(
            INFO, "Started: logged in to Bright, but the account has no meters to import."
        )
    else:
        meters = join_words([s.title.lower() for s in coordinator.streams])
        coordinator.activity.add(INFO, f"Started: logged in to Bright and found {meters}.")
    entry.runtime_data = coordinator

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    # The first run can backfill years of history (one request per 10 days), so it runs
    # in the background instead of holding up Home Assistant's start-up.
    entry.async_create_background_task(hass, coordinator.async_refresh(), f"{DOMAIN}_first_refresh")
    return True


async def async_unload_entry(hass: HomeAssistant, entry: GlowConfigEntry) -> bool:
    """Unload a config entry.

    A reload (after changing settings) keeps the page in the sidebar, so the page that saved
    them stays open; disabling the integration takes it away.
    """
    unloaded = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unloaded:
        await entry.runtime_data.activity.async_flush()
        if entry.disabled_by is not None:
            async_hide_panel(hass)
    return unloaded


async def async_remove_entry(hass: HomeAssistant, entry: GlowConfigEntry) -> None:
    """The integration was deleted: take the page away and delete the activity log."""
    async_hide_panel(hass)
    await ActivityLog(hass, entry.entry_id).async_remove()
