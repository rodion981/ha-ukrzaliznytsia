"""Schedule, departure board, and data-quality sensors."""

from datetime import UTC, datetime, timedelta

from homeassistant.components.sensor import SensorDeviceClass, SensorEntity, SensorEntityDescription
from homeassistant.const import EntityCategory
from homeassistant.core import callback

from .entity import ProfileEntity
from .source_parser import KYIV

_DIRECTIONAL = (
    SensorEntityDescription(key="next_train", icon="mdi:train"),
    SensorEntityDescription(
        key="next_departure", device_class=SensorDeviceClass.TIMESTAMP, icon="mdi:clock-start"
    ),
    SensorEntityDescription(
        key="next_arrival", device_class=SensorDeviceClass.TIMESTAMP, icon="mdi:clock-end"
    ),
    SensorEntityDescription(key="count_today", icon="mdi:calendar-today"),
    SensorEntityDescription(key="count_tomorrow", icon="mdi:calendar-arrow-right"),
    SensorEntityDescription(
        key="last_departure", device_class=SensorDeviceClass.TIMESTAMP, icon="mdi:clock-outline"
    ),
)
_BOARD = SensorEntityDescription(key="departures", icon="mdi:timetable")
_BOARD_LIMIT = 8
_OPERATIONAL = SensorEntityDescription(
    key="operational_freshness",
    icon="mdi:train-alert",
    device_class=SensorDeviceClass.ENUM,
    options=["fresh", "stale", "unavailable"],
    entity_category=EntityCategory.DIAGNOSTIC,
    entity_registry_enabled_default=False,
)
_PROFILE = (
    SensorEntityDescription(
        key="freshness",
        icon="mdi:calendar-check",
        device_class=SensorDeviceClass.ENUM,
        options=["fresh", "partial", "stale", "unavailable"],
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    SensorEntityDescription(
        key="last_sync",
        icon="mdi:update",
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
        + [
            DepartureBoardSensor(coordinator, _BOARD, direction)
            for direction in coordinator.directions
        ]
        + ([TimetableSensor(coordinator, _OPERATIONAL)] if coordinator.operations else [])
    )


def _departure_board(coordinator, direction, now):
    """Return future scheduled departures and the quality of the dates searched."""
    rows = []
    seen = set()
    today = now.astimezone(KYIV).date()
    threshold = now.astimezone(UTC)
    walk = coordinator.profile.walk_minutes + coordinator.profile.buffer_minutes
    operations = coordinator.operations
    for offset in range(coordinator.horizon):
        day = today + timedelta(days=offset)
        daily = []
        # This is a station board. The card, not the journey planner, applies walking time.
        for group in coordinator.journeys(day, direction):
            if group.trip.instance_id in seen:
                continue
            selected = next(
                (
                    leg
                    for leg in group.journeys
                    if leg.boarding.departure.astimezone(UTC) >= threshold
                ),
                None,
            )
            if selected is None:
                continue
            boarding = selected.boarding
            options = {}
            for leg in group.journeys:
                if leg.boarding.sequence == boarding.sequence:
                    stop = leg.arrival
                    option = {
                        "station_id": stop.station_id,
                        "station": stop.station_name or stop.station_id,
                        "arrival_time": stop.arrival.isoformat(),
                    }
                    if operations and (
                        arrival := operations.observations_for(group.trip, stop, now)
                    ):
                        option.update(arrival.attributes(now))
                    options.setdefault((stop.station_id, stop.arrival.isoformat()), option)
            seen.add(group.trip.instance_id)
            row = {
                "line": group.trip.number,
                "destination": selected.arrival.station_name or selected.arrival.station_id,
                "planned_departure": boarding.departure.isoformat(),
                "type": "suburban",
                "boarding_station": boarding.station_name or boarding.station_id,
                "arrival_time": selected.arrival.arrival.isoformat(),
                "arrival_options": list(options.values()),
                "instance_id": group.trip.instance_id,
                "walking_time": walk,
            }
            if operations and (
                update := operations.observations_for(group.trip, selected.arrival, now)
            ):
                details = update.attributes(now)
                row["operational_status"] = details["operational_status"]
                if details["operational_status"] == "cancelled":
                    row["cancelled"] = True
                elif details["expected_arrival"]:
                    row["expected_arrival"] = details["expected_arrival"]
            if operations and (
                note := _arrival_note(options.values(), coordinator.hass.config.language)
            ):
                row["notes"] = [note]
            daily.append((boarding.departure.astimezone(UTC), group.trip.instance_id, row))
        rows.extend(row for _, _, row in sorted(daily))
        if len(rows) >= _BOARD_LIMIT:
            break
    return rows[:_BOARD_LIMIT], coordinator.search_status(today, day, direction)


def _arrival_note(options, language):
    """Summarize arrival forecasts without populating M3's departure-time fields."""
    prefix, unit = ("Прогноз прибуття", "хв") if language == "uk" else ("Expected arrival", "min")
    forecasts = []
    for option in options:
        if time := option.get("expected_arrival"):
            clock = datetime.fromisoformat(time).astimezone(KYIV).strftime("%H:%M")
            forecasts.append(f"{option['station']} {clock} (+{option['delay_minutes']} {unit})")
            if len(forecasts) == 3:
                break
    return f"{prefix} {' · '.join(forecasts)}" if forecasts else None


class DepartureBoardSensor(ProfileEntity, SensorEntity):
    """Expose the next planned departures without recording their full payload."""

    _unrecorded_attributes = frozenset({"departures"})

    def __init__(self, coordinator, description, direction):
        super().__init__(coordinator, description, direction)
        self._departures, self._schedule_status = _departure_board(
            coordinator, direction, datetime.now(KYIV)
        )

    @property
    def available(self):
        return super().available and self._schedule_status != "unavailable"

    @property
    def native_value(self):
        if not self._departures and self._schedule_status == "partial":
            return None
        return len(self._departures)

    @property
    def extra_state_attributes(self):
        result = {
            "departures": self._departures,
            "schedule_status": self._schedule_status,
            "operational_status": "unknown",
        }
        if operations := self.coordinator.operations:
            result["operational_feed_status"] = operations.feed_status(datetime.now(UTC))
        return result

    @callback
    def _handle_coordinator_update(self):
        self._departures, self._schedule_status = _departure_board(
            self.coordinator, self.direction, datetime.now(KYIV)
        )
        super()._handle_coordinator_update()

    @callback
    def _tick(self, _now):
        self._handle_coordinator_update()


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
        if key == "operational_freshness":
            return self.coordinator.operations.feed_status(now)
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
        operations = self.coordinator.operations
        if self.entity_description.key == "operational_freshness":
            feed = operations.feed
            return {
                "source_available": feed.last_update_success and feed.last_success is not None,
                "last_success": feed.last_success.isoformat() if feed.last_success else None,
                "ambiguous_matches": operations.ambiguous,
                "unmatched_observations": operations.unmatched,
            }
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
            if operations and (
                update := operations.observations_for(item.trip, item.recommended.arrival, now)
            ):
                attributes.update(update.attributes(now))
        return attributes
