"""SP Group Home Assistant integration.

Setup imports homeassistant and every sibling that needs it inside
``async_setup_entry`` rather than at module scope: this is the package
``__init__``, so every ``custom_components.sp_group.*`` import runs it, and the
tests exercise the client, mapper, and history modules without homeassistant
installed. ``const`` has no homeassistant dependency and is imported here.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from .const import CONF_PASSWORD, DOMAIN, SERVICE_GET_HALF_HOURS, translated_error

if TYPE_CHECKING:
    from homeassistant.config_entries import ConfigEntry
    from homeassistant.core import HomeAssistant, ServiceCall, ServiceResponse
    from homeassistant.helpers.typing import ConfigType

    from .coordinator import SpGroupCoordinator

    type SpGroupConfigEntry = ConfigEntry[SpGroupCoordinator]

PLATFORMS = ["sensor"]


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Register the action that reads the half-hour archive."""
    import voluptuous as vol
    from homeassistant.core import SupportsResponse
    from homeassistant.helpers import config_validation as cv

    hass.services.async_register(
        DOMAIN,
        SERVICE_GET_HALF_HOURS,
        _async_get_half_hours,
        schema=vol.Schema(
            {
                vol.Required("config_entry_id"): cv.string,
                vol.Optional("start"): cv.datetime,
                vol.Optional("end"): cv.datetime,
            }
        ),
        supports_response=SupportsResponse.ONLY,
    )
    return True


async def _async_get_half_hours(call: ServiceCall) -> ServiceResponse:
    from homeassistant.config_entries import ConfigEntryState
    from homeassistant.exceptions import ServiceValidationError
    from homeassistant.util import dt as dt_util

    entry = call.hass.config_entries.async_get_entry(call.data["config_entry_id"])
    if (
        entry is None
        or entry.domain != DOMAIN
        or entry.state is not ConfigEntryState.LOADED
    ):
        raise ServiceValidationError(
            translation_domain=DOMAIN, translation_key="entry_not_loaded"
        )
    start = call.data.get("start")
    end = call.data.get("end")
    slots = await entry.runtime_data.async_half_hours(
        None if start is None else dt_util.as_utc(start),
        None if end is None else dt_util.as_utc(end),
    )
    return {"slots": slots}


async def async_setup_entry(hass: HomeAssistant, entry: SpGroupConfigEntry) -> bool:
    from homeassistant.exceptions import ConfigEntryAuthFailed, ConfigEntryNotReady

    from .client import AuthError, Session, SpGroupClient, UsageError
    from .const import (
        CONF_ACCESS_TOKEN,
        CONF_ID_TOKEN,
        CONF_REFRESH_TOKEN,
        OAUTH_ERROR_REQUIRES_VERIFICATION,
    )
    from .coordinator import SpGroupCoordinator

    _forget_password(hass, entry)

    access = entry.data.get(CONF_ACCESS_TOKEN)
    ident = entry.data.get(CONF_ID_TOKEN)
    refresh = entry.data.get(CONF_REFRESH_TOKEN)
    session = None
    if isinstance(access, str) and isinstance(ident, str) and access and ident:
        session = Session(
            access_token=access,
            id_token=ident,
            refresh_token=refresh if isinstance(refresh, str) else None,
        )
    client = SpGroupClient(session=session)
    coordinator = SpGroupCoordinator(hass, client, entry)
    try:
        await coordinator.async_config_entry_first_refresh()
    except AuthError as exc:
        if exc.error == OAUTH_ERROR_REQUIRES_VERIFICATION:
            raise ConfigEntryNotReady(
                str(exc), **translated_error(OAUTH_ERROR_REQUIRES_VERIFICATION, exc)
            ) from exc
        raise ConfigEntryAuthFailed(
            str(exc), **translated_error("auth_failed", exc)
        ) from exc
    except UsageError as exc:
        raise ConfigEntryNotReady(
            str(exc), **translated_error("usage_failed", exc)
        ) from exc
    entry.runtime_data = coordinator
    entry.async_on_unload(entry.add_update_listener(_async_entry_updated))
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    await coordinator.async_import_billed_history()
    return True


async def async_unload_entry(hass: HomeAssistant, entry: SpGroupConfigEntry) -> bool:
    await entry.runtime_data.async_stop_stats_import()
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)


async def async_remove_entry(hass: HomeAssistant, entry: SpGroupConfigEntry) -> None:
    from .coordinator import half_hour_store

    await half_hour_store(hass, entry).async_remove()


async def _async_entry_updated(hass: HomeAssistant, entry: SpGroupConfigEntry) -> None:
    """Options changed (the coordinator also updates data to persist tokens)."""
    await entry.runtime_data.async_options_updated()


def _forget_password(hass: HomeAssistant, entry: SpGroupConfigEntry) -> None:
    """Drop a password an earlier version kept on the entry.

    Only the token exchange needs the password, and the tokens it returns
    outlive it, so an entry written before it stopped being stored still
    carries the e-account password in ``.storage``. Nothing reads it back:
    reauth and reconfigure ask for it in the form. It runs from
    ``async_setup_entry`` before the update listener is registered, so the
    rewrite reloads nothing.
    """
    if CONF_PASSWORD not in entry.data:
        return
    kept = {key: value for key, value in entry.data.items() if key != CONF_PASSWORD}
    hass.config_entries.async_update_entry(entry, data=kept)
