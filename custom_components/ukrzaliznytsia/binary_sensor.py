"""Flag whether a reachable train remains today."""

from datetime import datetime

from homeassistant.components.binary_sensor import BinarySensorEntity, BinarySensorEntityDescription

from .entity import ProfileEntity
from .source_parser import KYIV


async def async_setup_entry(hass, entry, async_add_entities):
    coordinator = entry.runtime_data
    async_add_entities(
        [
            AvailableSensor(
                coordinator,
                BinarySensorEntityDescription(key="available_today", icon="mdi:train-variant"),
                direction,
            )
            for direction in coordinator.directions
        ]
    )


class AvailableSensor(ProfileEntity, BinarySensorEntity):
    @property
    def is_on(self):
        now = datetime.now(KYIV)
        if self.coordinator.journeys(now.date(), self.direction, ready_at=now, operational=True):
            return True
        if self.coordinator.direction_status(now.date(), self.direction) == "fresh":
            return False
        return None
