"""Home Assistant integration for Ukrainian suburban rail."""

from __future__ import annotations

from typing import TYPE_CHECKING

from homeassistant.helpers import config_validation as cv

from .client import TimetableClient
from .const import DOMAIN

if TYPE_CHECKING:
    from homeassistant.config_entries import ConfigEntry
    from homeassistant.core import HomeAssistant

PLATFORMS = ("sensor", "binary_sensor", "event")
CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)


def get_client(hass: HomeAssistant) -> TimetableClient:
    """Return the shared client, also used by the config flow."""
    from homeassistant.helpers.aiohttp_client import async_get_clientsession

    runtime = hass.data.setdefault(DOMAIN, {})
    if "client" not in runtime:
        runtime["client"] = TimetableClient(async_get_clientsession(hass))
    return runtime["client"]


async def async_setup(hass: HomeAssistant, config: dict) -> bool:
    from .services import register_actions

    register_actions(hass)
    return True


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    from .coordinator import ProfileCoordinator

    coordinator = ProfileCoordinator(hass, entry, get_client(hass))
    await coordinator.restore()
    entry.runtime_data = coordinator
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    entry.async_on_unload(entry.add_update_listener(_reload_entry))
    entry.async_create_background_task(
        hass, coordinator.async_refresh(), f"{DOMAIN} initial refresh"
    )
    return True


async def _reload_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    await hass.config_entries.async_reload(entry.entry_id)


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    coordinator = entry.runtime_data
    await coordinator.async_pause_updates()
    if await hass.config_entries.async_unload_platforms(entry, PLATFORMS):
        return True
    coordinator.resume_updates()
    return False


async def async_remove_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Remove the profile's persisted state when the user deletes its entry."""
    from homeassistant.helpers.storage import Store

    coordinator = getattr(entry, "runtime_data", None)
    if coordinator is not None:
        await coordinator.async_pause_updates()
    store = (
        coordinator.store
        if coordinator is not None
        else Store(hass, 1, f"{DOMAIN}.{entry.entry_id}")
    )
    await store.async_remove()
