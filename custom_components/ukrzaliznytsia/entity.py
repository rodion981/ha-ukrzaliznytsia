"""Shared entity identity and local schedule recalculation."""

from datetime import timedelta

from homeassistant.core import callback
from homeassistant.helpers.device_registry import DeviceEntryType, DeviceInfo
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN


def profile_device(coordinator):
    return DeviceInfo(
        identifiers={(DOMAIN, coordinator.profile.profile_id)},
        name=coordinator.profile.name,
        entry_type=DeviceEntryType.SERVICE,
    )


class ProfileEntity(CoordinatorEntity):
    """An entity scoped to a profile, optionally to one direction."""

    _attr_has_entity_name = True

    def __init__(self, coordinator, description, direction=None):
        super().__init__(coordinator)
        self.entity_description = description
        self.direction = direction
        self._attr_translation_key = description.key
        direction_part = f"_{direction}" if direction else ""
        self._attr_unique_id = f"{coordinator.profile.profile_id}{direction_part}_{description.key}"
        self._attr_device_info = profile_device(coordinator)
        if direction:
            self._attr_translation_key = f"{description.key}_{direction}"

    async def async_added_to_hass(self):
        await super().async_added_to_hass()
        if self.direction or self.entity_description.key in {"freshness", "operational_freshness"}:
            self.async_on_remove(
                async_track_time_interval(self.hass, self._tick, timedelta(minutes=1))
            )

    @callback
    def _tick(self, _now):
        self.async_write_ha_state()
