"""Small schedule and data-quality sensors."""

from datetime import UTC, datetime, timedelta

from homeassistant.components.sensor import SensorDeviceClass, SensorEntity, SensorEntityDescription
from homeassistant.const import EntityCategory

from .entity import ProfileEntity
from .source_parser import KYIV

_DIRECTIONAL = (
    SensorEntityDescription(key="next_train"),
    SensorEntityDescription(key="next_departure", device_class=SensorDeviceClass.TIMESTAMP),
    SensorEntityDescription(key="next_arrival", device_class=SensorDeviceClass.TIMESTAMP),
    SensorEntityDescription(key="count_today", native_unit_of_measurement="trips"),
    SensorEntityDescription(key="count_tomorrow", native_unit_of_measurement="trips"),
    SensorEntityDescription(key="last_departure", device_class=SensorDeviceClass.TIMESTAMP),
)
_PROFILE = (
    SensorEntityDescription(
        key="freshness",
        device_class=SensorDeviceClass.ENUM,
        options=["fresh", "partial", "stale", "unavailable"],
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    SensorEntityDescription(
        key="last_sync",
        device_class=SensorDeviceClass.TIMESTAMP,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
)


async def async_setup_entry(hass, entry, async_add_entities):
    coordinator = entry.runtime_data
    async_add_entities(
        [
            TimetableSensor(coordinator, description, direction)
            for direction in coordinator.directions
            for description in _DIRECTIONAL
        ]
        + [TimetableSensor(coordinator, description) for description in _PROFILE]
    )


class TimetableSensor(ProfileEntity, SensorEntity):
    @property
    def native_value(self):
        now = datetime.now(KYIV)
        day = now.date()
        key = self.entity_description.key
        if key == "last_sync":
            return self.coordinator.last_sync
        if key == "freshness":
            return self.coordinator.data.get(day, "unavailable")
        if key == "count_tomorrow":
            day += timedelta(days=1)
        status = self.coordinator.direction_status(day, self.direction)
        if key.startswith("count_"):
            if status not in ("fresh", "stale"):
                return None
            return len(self.coordinator.journeys(day, self.direction))
        if key == "last_departure":
            if status not in ("fresh", "stale"):
                return None
            groups = self.coordinator.journeys(day, self.direction)
            return max(
                (
                    leg.boarding.departure.astimezone(UTC)
                    for item in groups
                    for leg in item.journeys
                ),
                default=None,
            )
        _, groups = self.coordinator.next_journeys(now, self.direction)
        if not groups:
            return None
        group = groups[0]
        if key == "next_train":
            return group.trip.number
        selected = group.recommended
        return (
            selected.boarding.departure if key == "next_departure" else selected.arrival.arrival
        ).astimezone(UTC)

    @property
    def extra_state_attributes(self):
        if self.entity_description.key == "freshness":
            return {
                "operational_status": "unknown",
                "source_issues": sorted(self.coordinator.issues),
            }
        if self.entity_description.key not in {"next_train", "next_departure", "next_arrival"}:
            return None
        now = datetime.now(KYIV)
        day, groups = self.coordinator.next_journeys(now, self.direction)
        last_searched = day if groups else now.date() + timedelta(days=self.coordinator.horizon - 1)
        attributes = {
            "schedule_status": self.coordinator.direction_status(day, self.direction),
            "search_status": self.coordinator.search_status(
                now.date(), last_searched, self.direction
            ),
            "operational_status": "unknown",
        }
        if groups:
            item = groups[0]
            attributes.update(
                instance_id=item.trip.instance_id,
                boarding_station_id=item.recommended.boarding.station_id,
                arrival_station_id=item.recommended.arrival.station_id,
            )
        return attributes
