"""Expose durable schedule changes through an Event entity."""

from homeassistant.components.event import EventEntity
from homeassistant.core import callback
from homeassistant.helpers.dispatcher import async_dispatcher_connect

from .const import EVENT_TYPES
from .entity import profile_device
from .operational_profile import OPERATIONAL_EVENT_TYPES


def _compact(value):
    """Project journal values to bounded event attributes."""
    if isinstance(value, str):
        return value[:160]
    if value is None or isinstance(value, (int, float, bool)):
        return value
    if isinstance(value, dict):
        return {
            key: _compact(value[key])
            for key in (
                "number",
                "departure",
                "arrival",
                "instance_id",
                "start",
                "end",
                "minutes",
                "days",
                "valid_from",
                "valid_until",
            )
            if key in value and isinstance(value[key], (str, int, float, bool))
        }
    if isinstance(value, (list, tuple)):
        return {"count": len(value)}
    return None


async def async_setup_entry(hass, entry, async_add_entities):
    coordinator = entry.runtime_data
    entities = [ScheduleChangeEvent(coordinator)]
    if coordinator.operations is not None:
        entities.append(OperationalChangeEvent(coordinator))
    async_add_entities(entities)


class OperationalChangeEvent(EventEntity):
    """Notify about a committed, positively matched operational transition."""

    _attr_has_entity_name = True
    _attr_translation_key = "operational_change"
    _attr_icon = "mdi:train-alert"
    _attr_event_types = list(OPERATIONAL_EVENT_TYPES)

    def __init__(self, coordinator):
        self._operations = coordinator.operations
        self._attr_unique_id = f"{coordinator.profile.profile_id}_operational_change"
        self._attr_device_info = profile_device(coordinator)

    async def async_added_to_hass(self):
        await super().async_added_to_hass()
        self.async_on_remove(
            async_dispatcher_connect(self.hass, self._operations.signal, self._change)
        )

    @callback
    def _change(self, event):
        attributes = dict(event)
        event_type = attributes.pop("event_type")
        self._trigger_event(event_type, attributes)
        self.async_write_ha_state()


class ScheduleChangeEvent(EventEntity):
    _attr_has_entity_name = True
    _attr_icon = "mdi:calendar-alert"
    _attr_translation_key = "schedule_change"
    _attr_event_types = list(EVENT_TYPES)

    def __init__(self, coordinator):
        self.coordinator = coordinator
        self._attr_unique_id = f"{coordinator.profile.profile_id}_schedule_change"
        self._attr_device_info = profile_device(coordinator)

    async def async_added_to_hass(self):
        await super().async_added_to_hass()
        self.async_on_remove(
            async_dispatcher_connect(self.hass, self.coordinator.signal, self._change)
        )

    @callback
    def _change(self, event):
        event_type = event["event_type"]
        self._trigger_event(
            event_type,
            {
                key: _compact(value) if key in ("previous", "new") else value
                for key, value in event.items()
                if key != "event_type"
            },
        )
        self.async_write_ha_state()
