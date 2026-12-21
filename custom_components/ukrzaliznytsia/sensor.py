"""Schedule, departure board, and data-quality sensors."""

from datetime import UTC, datetime, timedelta

from homeassistant.components.sensor import SensorDeviceClass, SensorEntity, SensorEntityDescription
from homeassistant.const import EntityCategory
from homeassistant.core import callback
from homeassistant.helpers.event import async_call_later

from .boarding import boarding_options, option_fields
from .entity import ProfileEntity
from .planner import leave_at, merge_groups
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
    profile = coordinator.profile
    today = now.astimezone(KYIV).date()
    instant = now.astimezone(UTC)
    operations = coordinator.operations
    groups = []
    future = set()
    for offset in range(coordinator.horizon):
        day = today + timedelta(days=offset)
        overnight = False
        for group in coordinator.journeys(day, direction):
            if any(leg.boarding.departure.astimezone(UTC) >= instant for leg in group.journeys):
                groups.append(group)
                future.add(group.trip.instance_id)
                overnight |= any(s.departure and s.departure.date() > day for s in group.trip.stops)
        if len(future) >= _BOARD_LIMIT and not overnight:
            break
    rows = []
    for group in merge_groups(groups, profile, direction, "departure"):
        legs = [leg for leg in group.journeys if leg.boarding.departure.astimezone(UTC) >= instant]
        selected = legs[0]
        if profile.board_primary == "reachable_first":
            selected = next(
                (leg for leg in legs if leave_at(profile, leg.boarding).astimezone(UTC) >= instant),
                selected,
            )
        rows.append(
            (selected.boarding.departure.astimezone(UTC), group.trip.instance_id, group, selected)
        )
    result = []
    for _, _, group, selected in sorted(rows, key=lambda row: row[:2])[:_BOARD_LIMIT]:
        options = boarding_options(group, profile, operations, now)
        primary = next(o for o in options if o["sequence"] == selected.boarding.sequence)
        arrival = next(
            a for a in primary["arrival_options"] if a["sequence"] == selected.arrival.sequence
        )
        legacy = [
            {k: v for k, v in a.items() if k != "sequence"} for a in primary["arrival_options"]
        ]
        row = {
            "line": group.trip.number,
            "destination": arrival["station"],
            "planned_departure": primary["planned_departure"],
            "type": "suburban",
            "boarding_station": primary["station"],
            "arrival_time": arrival["arrival_time"],
            "arrival_options": legacy,
            "instance_id": group.trip.instance_id,
            "walking_time": primary["walking_time"],
        }
        origins = profile.origins if direction == "forward" else profile.destinations
        if len(origins) > 1 or len(options) > 1 or profile.station_walk_minutes:
            row.update(
                option_fields(options, selected, limit=32),
                stop=primary["station"],
                boarding_station_id=primary["station_id"],
                leave_at=primary["leave_at"],
                reachable=primary["reachable"],
                available=primary["available"],
            )
        if "operational_status" in arrival:
            row["operational_status"] = arrival["operational_status"]
            if arrival["operational_status"] == "cancelled":
                row["cancelled"] = True
            elif arrival.get("expected_arrival"):
                row["expected_arrival"] = arrival["expected_arrival"]
        notes = []
        if len(origins) > 1:
            label = "Посадка" if coordinator.hass.config.language == "uk" else "Board at"
            notes.append(f"{label} {primary['station']}")
        if operations and (note := _arrival_note(legacy, coordinator.hass.config.language)):
            notes.append(note)
        if notes:
            row["notes"] = [" · ".join(notes)]
        result.append(row)
    return result, coordinator.search_status(today, day, direction)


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
        self._cancel_boundary = None
        self._departures, self._schedule_status = _departure_board(
            coordinator, direction, datetime.now(KYIV)
        )

    async def async_added_to_hass(self):
        await super().async_added_to_hass()
        self.async_on_remove(self._clear_boundary)
        self._schedule_boundary()

    @callback
    def _clear_boundary(self):
        if self._cancel_boundary:
            self._cancel_boundary()
            self._cancel_boundary = None

    @callback
    def _schedule_boundary(self):
        # A card with hide_unreachable must switch before the next minute tick.
        self._clear_boundary()
        now = datetime.now(UTC)
        boundaries = [
            datetime.fromisoformat(option[field])
            for row in self._departures
            for option in (row, *row.get("boarding_options", ()))
            for field in ("leave_at", "planned_departure")
            if field in option
        ]
        delay = min(
            ((point - now).total_seconds() for point in boundaries if point >= now), default=60
        )
        if delay < 60:
            self._cancel_boundary = async_call_later(self.hass, delay + 0.01, self._tick)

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
        self._schedule_boundary()
        super()._handle_coordinator_update()

    @callback
    def _tick(self, _now):
        self._handle_coordinator_update()


class TimetableSensor(ProfileEntity, SensorEntity):
    _unrecorded_attributes = frozenset(
        {
            "publication_age_seconds",
            "publication_age_at_fetch_seconds",
            "poll_interval_seconds",
            "poll_reason",
            "rejection_reasons",
            "last_match",
            "source_published_at",
            "last_attempt",
            "next_retry_at",
            "response_size_bytes",
        }
    )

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
            return operations.diagnostics(datetime.now(UTC))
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
