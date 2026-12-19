"""The Glow Statistics page in Home Assistant's sidebar.

The page (``frontend/glow-panel.js``) is a small web component without dependencies. It has an
Overview (the last 30 days' cost, a card per meter and the connection to Hildebrand Glow with its
activity log) and,
for administrators, Settings: every setting of the integration (Configure only links here), a
re-import and the Bright login. It gets its data over four websocket commands:

* ``glow_statistics/overview``: the Overview (any user who can see the page);
* ``glow_statistics/settings``: the options as they are, and the login's email (administrators);
* ``glow_statistics/save_settings``: check and save the options, then reload (administrators);
* ``glow_statistics/save_account``: check a new Bright login with Glow, save it, then reload
  (administrators). A reload also ends Home Assistant's "log in again" prompt.

The page layout and its "Connection to Hildebrand Glow" section follow the Overview and its
"Link to Bright" section of david40i9's ha-glow-dcc integration (https://github.com/david40i9/ha-glow-dcc).
"""

from __future__ import annotations

import hashlib
import logging
from pathlib import Path
from typing import Any

import voluptuous as vol
from homeassistant.components import frontend, panel_custom, websocket_api
from homeassistant.components.http import StaticPathConfig
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import CONF_PASSWORD, CONF_USERNAME
from homeassistant.core import HomeAssistant, callback

from .activity import INFO
from .config_flow import validate_login
from .const import (
    BACKFILL_DAYS_RANGE,
    CONF_BACKFILL_DAYS,
    CONF_LOOKBACK_DAYS,
    CONF_OVERRIDES,
    CONF_SCAN_INTERVAL,
    CONF_SHOW_PANEL,
    DOMAIN,
    LOOKBACK_DAYS_RANGE,
    NAME,
    PANEL_URL_PATH,
    PRICE_RANGE,
    SCAN_INTERVAL_RANGE,
)
from .coordinator import GlowConfigEntry
from .octopus import AGILE_OUTGOING, REGIONS
from .overview import async_overview
from .settings import SettingsError, check_options, current_options

_LOGGER = logging.getLogger(__name__)

PANEL_ICON = "mdi:meter-electric-outline"
WEBCOMPONENT = "glow-statistics-panel"
STATIC_URL = f"/{DOMAIN}/glow-panel.js"
PANEL_JS = Path(__file__).parent / "frontend" / "glow-panel.js"
# Set in hass.data once the script is served (a static path cannot be removed again).
_STATIC_SERVED = f"{DOMAIN}_panel_static"
# Set in hass.data while this integration's page is in the sidebar; only that page is removed.
_PANEL_ADDED = f"{DOMAIN}_panel_added"


def _loaded_entry(hass: HomeAssistant) -> GlowConfigEntry | None:
    entries: list[GlowConfigEntry] = hass.config_entries.async_loaded_entries(DOMAIN)
    return entries[0] if entries else None


def _any_entry(hass: HomeAssistant) -> GlowConfigEntry | None:
    entries = hass.config_entries.async_entries(DOMAIN)
    return entries[0] if entries else None


# ------------------------------------------------------------ websocket


@websocket_api.websocket_command({vol.Required("type"): f"{DOMAIN}/overview"})
@websocket_api.async_response
async def ws_overview(
    hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]
) -> None:
    """Send the Overview."""
    entry = _loaded_entry(hass)
    if entry is None:
        any_entry = _any_entry(hass)
        connection.send_result(
            msg["id"],
            {
                "loaded": False,
                "state": any_entry.state.value if any_entry else None,
                "reason": any_entry.reason if any_entry else None,
                "can_edit": connection.user.is_admin,
            },
        )
        return
    result = await async_overview(hass, entry)
    result["can_edit"] = connection.user.is_admin
    connection.send_result(msg["id"], result)


@websocket_api.websocket_command({vol.Required("type"): f"{DOMAIN}/settings"})
@websocket_api.require_admin
@callback
def ws_settings(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    """Send the options as they are, with their limits."""
    entry = _any_entry(hass)
    if entry is None:
        connection.send_error(msg["id"], websocket_api.ERR_NOT_FOUND, f"{NAME} is not set up.")
        return
    connection.send_result(
        msg["id"],
        {
            "options": current_options(entry.options),
            "username": entry.data.get(CONF_USERNAME),
            "loaded": entry.state is ConfigEntryState.LOADED,
            # For export overrides that follow Octopus Agile Outgoing.
            "octopus": {"product": AGILE_OUTGOING, "regions": REGIONS},
            "limits": {
                CONF_SCAN_INTERVAL: SCAN_INTERVAL_RANGE,
                CONF_LOOKBACK_DAYS: LOOKBACK_DAYS_RANGE,
                CONF_BACKFILL_DAYS: BACKFILL_DAYS_RANGE,
                "price": PRICE_RANGE,
            },
        },
    )


def _changes(old: dict[str, Any], new: dict[str, Any]) -> str:
    """What changed, for the activity log."""
    parts = []
    if old[CONF_SCAN_INTERVAL] != new[CONF_SCAN_INTERVAL]:
        parts.append(f"refresh every {new[CONF_SCAN_INTERVAL]} min")
    if old[CONF_LOOKBACK_DAYS] != new[CONF_LOOKBACK_DAYS]:
        parts.append(f"look back {new[CONF_LOOKBACK_DAYS]} days")
    if old[CONF_BACKFILL_DAYS] != new[CONF_BACKFILL_DAYS]:
        parts.append(f"backfill limit {new[CONF_BACKFILL_DAYS]} days")
    if old[CONF_OVERRIDES] != new[CONF_OVERRIDES]:
        parts.append(f"tariff overrides ({len(new[CONF_OVERRIDES])})")
    if old[CONF_SHOW_PANEL] != new[CONF_SHOW_PANEL]:
        parts.append("page " + ("shown in" if new[CONF_SHOW_PANEL] else "hidden from") + " the sidebar")
    return ", ".join(parts)


@websocket_api.websocket_command(
    {vol.Required("type"): f"{DOMAIN}/save_settings", vol.Required("options"): dict}
)
@websocket_api.require_admin
@websocket_api.async_response
async def ws_save_settings(
    hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]
) -> None:
    """Check and save the options, then reload the integration so they take effect."""
    entry = _any_entry(hass)
    if entry is None:
        connection.send_error(msg["id"], websocket_api.ERR_NOT_FOUND, f"{NAME} is not set up.")
        return
    try:
        options = check_options(msg["options"])
    except SettingsError as err:
        connection.send_error(msg["id"], websocket_api.ERR_INVALID_FORMAT, str(err))
        return
    old = current_options(entry.options)
    changed = _changes(old, options)
    if changed:
        if entry.state is ConfigEntryState.LOADED:
            coordinator = entry.runtime_data
            coordinator.activity.add(INFO, f"Settings changed on this page: {changed}.")
            await coordinator.activity.async_flush()
        hass.config_entries.async_update_entry(entry, options={**entry.options, **options})
        hass.config_entries.async_schedule_reload(entry.entry_id)
    connection.send_result(msg["id"], {"options": options, "reloading": bool(changed)})


LOGIN_ERRORS = {
    "invalid_auth": "Bright didn't accept that email address and password.",
    "cannot_connect": "Couldn't reach Glow to check the login. Try again in a minute.",
    "no_meters": "That Bright account has no electricity or gas meters.",
}
WRONG_ACCOUNT = (
    "That login is for a different Glow account, whose readings would be mixed into these "
    "statistics. To switch accounts, delete Glow Statistics and add it again with the other login."
)


@websocket_api.websocket_command(
    {
        vol.Required("type"): f"{DOMAIN}/save_account",
        vol.Required(CONF_USERNAME): vol.All(str, vol.Strip, vol.Length(min=1)),
        vol.Required(CONF_PASSWORD): vol.All(str, vol.Length(min=1)),
    }
)
@websocket_api.require_admin
@websocket_api.async_response
async def ws_save_account(
    hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]
) -> None:
    """Check a new Bright login with Glow, save it and reload. The password is never sent back."""
    entry = _any_entry(hass)
    if entry is None:
        connection.send_error(msg["id"], websocket_api.ERR_NOT_FOUND, f"{NAME} is not set up.")
        return
    username, password = msg[CONF_USERNAME], msg[CONF_PASSWORD]
    unique_id, errors = await validate_login(hass, username, password)
    if errors:
        code = errors["base"]
        connection.send_error(msg["id"], code, LOGIN_ERRORS.get(code, code))
        return
    if entry.unique_id and unique_id != entry.unique_id:
        connection.send_error(msg["id"], "wrong_account", WRONG_ACCOUNT)
        return
    if entry.state is ConfigEntryState.LOADED:
        coordinator = entry.runtime_data
        coordinator.activity.add(INFO, "Bright login changed on this page.")
        await coordinator.activity.async_flush()
    hass.config_entries.async_update_entry(
        entry,
        title=f"{NAME} ({username})",
        data={**entry.data, CONF_USERNAME: username, CONF_PASSWORD: password},
    )
    hass.config_entries.async_schedule_reload(entry.entry_id)
    connection.send_result(msg["id"], {"username": username, "reloading": True})


@callback
def async_register_websocket(hass: HomeAssistant) -> None:
    """Register the page's websocket commands (once, when the integration is set up)."""
    websocket_api.async_register_command(hass, ws_overview)
    websocket_api.async_register_command(hass, ws_settings)
    websocket_api.async_register_command(hass, ws_save_settings)
    websocket_api.async_register_command(hass, ws_save_account)


# --------------------------------------------------------------- sidebar


def shows_panel(entry: GlowConfigEntry) -> bool:
    """Whether the page should be in the sidebar (on unless turned off)."""
    return bool(entry.options.get(CONF_SHOW_PANEL, True))


async def async_show_panel(hass: HomeAssistant) -> None:
    """Serve the page and add it to the sidebar, unless it is there already.

    Something else at the page's address (a dashboard someone made) is left alone.
    """
    if hass.data.get(_PANEL_ADDED):
        return
    if frontend.async_panel_exists(hass, PANEL_URL_PATH):
        _LOGGER.warning(
            "The %s page is not in the sidebar: something else already uses /%s", NAME, PANEL_URL_PATH
        )
        return
    if not hass.data.get(_STATIC_SERVED) and hass.http is not None:
        await hass.http.async_register_static_paths(
            [StaticPathConfig(STATIC_URL, str(PANEL_JS), cache_headers=False)]
        )
        hass.data[_STATIC_SERVED] = True
    # The file's hash in the address makes browsers and the app load a new version after an update.
    digest = await hass.async_add_executor_job(_file_hash)
    await panel_custom.async_register_panel(
        hass,
        frontend_url_path=PANEL_URL_PATH,
        webcomponent_name=WEBCOMPONENT,
        sidebar_title=NAME,
        sidebar_icon=PANEL_ICON,
        module_url=f"{STATIC_URL}?v={digest}",
        require_admin=False,
    )
    hass.data[_PANEL_ADDED] = True


def _file_hash() -> str:
    return hashlib.sha256(PANEL_JS.read_bytes()).hexdigest()[:12]


@callback
def async_hide_panel(hass: HomeAssistant) -> None:
    """Take the page out of the sidebar, if this integration added it."""
    if hass.data.pop(_PANEL_ADDED, None):
        frontend.async_remove_panel(hass, PANEL_URL_PATH, warn_if_unknown=False)
