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
        from homeassistant.helpers.storage import Store

        runtime["client"] = TimetableClient(async_get_clientsession(hass))
        runtime["client"].budget_store = Store(hass, 1, f"{DOMAIN}.budget", atomic_writes=True)
    return runtime["client"]


async def async_setup(hass: HomeAssistant, config: dict) -> bool:
    from .services import register_actions

    register_actions(hass)
    return True


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    from .coordinator import ProfileCoordinator

    coordinator = ProfileCoordinator(hass, entry, get_client(hass))
    await coordinator.restore()
    if entry.data.get("operational_monitoring", False):
        from .operational_feed import OperationalFeed
        from .operational_profile import OperationalProfile

        runtime = hass.data[DOMAIN]
        if "operational_feed" not in runtime:
            runtime["operational_feed"] = OperationalFeed(hass)
        feed = runtime["operational_feed"]
        coordinator.operations = OperationalProfile(coordinator, feed)
        await coordinator.operations.restore()
    entry.runtime_data = coordinator
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    if coordinator.operations is not None:
        coordinator.operations.start()
        if coordinator.operations.feed.data is None:
            entry.async_create_background_task(
                hass,
                coordinator.operations.feed.async_request_refresh(),
                f"{DOMAIN} operational refresh",
            )
    entry.async_on_unload(entry.add_update_listener(_reload_entry))
    entry.async_create_background_task(
        hass, coordinator.async_refresh(), f"{DOMAIN} initial refresh"
    )
    return True


async def _reload_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    if not entry.runtime_data.update_local_settings(entry):
        await hass.config_entries.async_reload(entry.entry_id)


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    coordinator = entry.runtime_data
    await coordinator.async_pause_updates()
    if coordinator.operations is not None:
        await coordinator.operations.stop()
    if await hass.config_entries.async_unload_platforms(entry, PLATFORMS):
        return True
    coordinator.resume_updates()
    if coordinator.operations is not None:
        coordinator.operations.start()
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
    await Store(hass, 1, f"{DOMAIN}.{entry.entry_id}.operations").async_remove()
