"""Native Home Assistant actions with JSON-compatible responses."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta

import voluptuous as vol
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant, ServiceCall, SupportsResponse
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import device_registry as dr

from .const import DOMAIN, EVENT_TYPES, SOURCE_URL
from .operational_profile import OPERATIONAL_EVENT_TYPES
from .source_parser import KYIV

_PROFILE = {
    vol.Exclusive("profile_id", "profile"): cv.string,
    vol.Exclusive("device_id", "profile"): cv.string,
}


def _local_time(value):
    value = cv.time(value)
    if value.tzinfo is not None:
        raise vol.Invalid("use a local wall time without a UTC offset")
    return value


_DAY = {
    **_PROFILE,
    vol.Optional("direction", default="forward"): vol.In(("forward", "reverse")),
    vol.Optional("date"): cv.date,
    vol.Optional("from_time"): _local_time,
    vol.Optional("to_time"): _local_time,
    vol.Optional("limit", default=10): vol.All(vol.Coerce(int), vol.Range(min=1, max=50)),
}


def _aware_datetime(value):
    value = cv.datetime(value)
    if value.utcoffset() is None:
        raise vol.Invalid("arrive_by_datetime must include a UTC offset")
    return value


def _coordinator(hass, data):
    profile_id = data.get("profile_id")
    if device_id := data.get("device_id"):
        device = dr.async_get(hass).async_get(device_id)
        if device:
            profile_id = next(
                (value for domain, value in device.identifiers if domain == DOMAIN), None
            )
    entry = hass.config_entries.async_get_entry(profile_id) if profile_id else None
    if entry is None or entry.domain != DOMAIN or entry.state != ConfigEntryState.LOADED:
        raise ServiceValidationError("Select a loaded Ukrzaliznytsia profile")
    return entry.runtime_data


def _journey_response(coordinator, data, *, find=False) -> dict:
    now = datetime.now(KYIV)
    day = data.get("date", now.date())
    if not now.date() <= day < now.date() + timedelta(days=coordinator.horizon):
        raise ServiceValidationError("Date is outside the configured schedule horizon")
    direction = data["direction"]
    if direction not in coordinator.directions:
        raise ServiceValidationError("This direction is disabled for the profile")
    filters = {
        name: data[name]
        for name in (
            "from_time",
            "to_time",
            "arrive_by",
            "arrive_by_datetime",
            "sort",
            "walk_minutes",
        )
        if name in data
    }
    if alternative := data.get("alternative_to"):
        filters["excluded"] = frozenset({alternative})
    if find and "date" not in data:
        day, items = coordinator.next_journeys(now, direction, **filters)
    else:
        if find:
            filters["ready_at"] = now
        items = coordinator.journeys(day, direction, operational=find, **filters)
    mode = data.get("mode", "all")
    if mode == "first":
        selected = items[:1]
    elif mode == "last":
        selected = _last_boarding(items)
    else:
        selected = items[: data["limit"]]
    status = coordinator.direction_status(day, direction)
    search_status = status
    if find and "date" not in data:
        last_searched = day if items else now.date() + timedelta(days=coordinator.horizon - 1)
        if deadline := data.get("arrive_by_datetime"):
            last_searched = max(now.date(), min(last_searched, deadline.astimezone(KYIV).date()))
        search_status = coordinator.search_status(now.date(), last_searched, direction)
    return {
        "schema_version": 1,
        "profile_id": coordinator.profile.profile_id,
        "direction": direction,
        "date": day.isoformat(),
        "generated_at": now.isoformat(),
        "schedule_status": status,
        "search_status": search_status,
        "source_url": SOURCE_URL,
        "operational_status": "unknown",
        "operational_feed_status": coordinator.operations.feed_status(now)
        if coordinator.operations
        else "disabled",
        "total": len(items),
        "truncated": len(items) > len(selected),
        "journeys": [_serialize_journey(coordinator, item, data, now, find) for item in selected],
    }


def _serialize_journey(coordinator, item, data, now, find):
    result = {**item.to_dict(), "operational_status": "unknown", "delay_minutes": None}
    if operations := coordinator.operations:
        for pair, leg in zip(result["journeys"], item.journeys, strict=True):
            if reading := operations.observations_for(item.trip, leg.arrival, now):
                pair.update(reading.attributes(now))
        leg = item.recommended
        if reading := operations.observations_for(item.trip, leg.arrival, now):
            attributes = reading.attributes(now)
            result.update(attributes)
            result["recommended"].update(attributes)
        if find:
            walk = data.get("walk_minutes", coordinator.profile.walk_minutes)
            ready = leg.boarding.departure.astimezone(UTC) - timedelta(
                minutes=walk + coordinator.profile.buffer_minutes
            )
            result["recommended_leave_at"] = ready.astimezone(KYIV).isoformat()
    return result


def _last_boarding(items):
    result = max(
        ((item, leg) for item in items for leg in item.journeys),
        key=lambda option: option[1].boarding.departure.astimezone(UTC),
        default=None,
    )
    if result is None:
        return ()
    item, leg = result
    return (replace(item, recommended=leg, sort="last_departure"),)


def register_actions(hass: HomeAssistant) -> None:
    async def get_departures(call: ServiceCall) -> dict:
        return _journey_response(_coordinator(hass, call.data), call.data)

    async def find_journeys(call: ServiceCall) -> dict:
        return _journey_response(_coordinator(hass, call.data), call.data, find=True)

    async def get_schedule_changes(call: ServiceCall) -> dict:
        coordinator = _coordinator(hass, call.data)
        data = call.data
        entries = coordinator.journal.to_dict()["journal"]
        after = data["cursor"]
        types = data.get("types")
        since = data.get("since")
        if since is not None and since.utcoffset() is None:
            raise ServiceValidationError("The since timestamp must include a UTC offset")
        matched = [
            item
            for item in entries
            if item["cursor"] > after
            and (types is None or item["event_type"] in types)
            and (data.get("direction") is None or item["direction"] == data["direction"])
            and (since is None or datetime.fromisoformat(item["detected_at"]) >= since)
        ]
        page = matched[: data["limit"]]
        head = entries[0]["cursor"] if entries else None
        return {
            "schema_version": 1,
            "profile_id": coordinator.profile.profile_id,
            "changes": page,
            "next_cursor": page[-1]["cursor"]
            if len(matched) > len(page)
            else max(after, entries[-1]["cursor"] if entries else 0),
            "oldest_cursor": head,
            "history_truncated": head is not None and after < head - 1,
            "has_more": len(matched) > len(page),
        }

    async def get_operational_changes(call: ServiceCall) -> dict:
        coordinator = _coordinator(hass, call.data)
        fields = call.data
        if coordinator.operations is not None:
            entries = coordinator.operations.journal
        else:
            # The journal remains readable when the user pauses monitoring.
            from homeassistant.helpers.storage import Store

            stored = await Store(
                hass, 1, f"{DOMAIN}.{coordinator.profile.profile_id}.operations"
            ).async_load()
            entries = stored.get("journal", []) if stored else []
        cursor = fields["cursor"]
        types = fields.get("types")
        direction = fields.get("direction")
        matched = [
            entry
            for entry in entries
            if entry["cursor"] > cursor
            and (types is None or entry["event_type"] in types)
            and (direction is None or entry["direction"] == direction)
        ]
        page = matched[: fields["limit"]]
        more = len(matched) > len(page)
        return {
            "schema_version": 1,
            "profile_id": coordinator.profile.profile_id,
            "changes": page,
            "next_cursor": page[-1]["cursor"]
            if more
            else max(cursor, entries[-1]["cursor"] if entries else 0),
            "oldest_cursor": entries[0]["cursor"] if entries else None,
            "history_truncated": bool(entries and cursor < entries[0]["cursor"] - 1),
            "has_more": more,
        }

    async def get_operational_diagnostics(call: ServiceCall) -> dict:
        coordinator = _coordinator(hass, call.data)
        if operations := coordinator.operations:
            return operations.diagnostics(
                datetime.now(UTC), call.data.get("train_number"), include_rejections=True
            )
        return {"match_state": "disabled"}

    async def get_schedule_diagnostics(call: ServiceCall) -> dict:
        c = _coordinator(hass, call.data)
        today = datetime.now(KYIV).date()
        dates = [today + timedelta(days=i) for i in range(c.horizon)]
        if "date" in call.data:
            if call.data["date"] not in dates:
                raise ServiceValidationError("Date is outside the configured schedule horizon")
            dates = [call.data["date"]]
        if "direction" in call.data and call.data["direction"] not in c.directions:
            raise ServiceValidationError("Direction disabled")
        directions = [call.data["direction"]] if "direction" in call.data else c.directions
        rows = []
        anchors = {}
        for day in dates:
            for direction in directions:
                keys = c._anchor_days(day, direction)
                status = c.direction_status(day, direction)
                reasons = {reason for key in keys for reason in c.deferred.get(key, ())}
                if c._proof_key(day, direction) in c.disputed:
                    reasons.add("removal_unverified")
                for key in keys:
                    if key.isoformat() not in anchors:
                        anchors[key.isoformat()] = c.client.progress(
                            c.profile, key, call.data["include_candidates"]
                        )
                rows.append(
                    {
                        "date": day.isoformat(),
                        "direction": direction,
                        "status": status,
                        "materialized": len(
                            c.journeys(day, direction, from_time=None, to_time=None)
                        ),
                        "anchors": [key.isoformat() for key in keys],
                        "defer_reasons": sorted(reasons)
                        or ([] if status == "fresh" else ["awaiting_turn"]),
                    }
                )
        return {
            "profile_id": c.profile.profile_id,
            "days": rows,
            "anchors": anchors,
            "deferred_tasks": sum(r["status"] != "fresh" for r in rows),
            "next_cycle": c.next_refresh.isoformat() if c.next_refresh else None,
            "shared": c.client.metrics(),
        }

    schemas = {
        "get_schedule_diagnostics": (
            get_schedule_diagnostics,
            {
                **_PROFILE,
                vol.Optional("date"): cv.date,
                vol.Optional("direction"): vol.In(("forward", "reverse")),
                vol.Optional("include_candidates", default=False): cv.boolean,
            },
        ),
        "get_operational_diagnostics": (
            get_operational_diagnostics,
            {
                **_PROFILE,
                vol.Optional("train_number"): vol.All(
                    cv.string, vol.Match(r"^\d{1,8}(/\d{1,8})?$")
                ),
            },
        ),
        "get_departures": (
            get_departures,
            {**_DAY, vol.Optional("mode", default="all"): vol.In(("all", "first", "last"))},
        ),
        "find_journeys": (
            find_journeys,
            {
                **_DAY,
                vol.Exclusive("arrive_by", "arrival_deadline"): _local_time,
                vol.Exclusive("arrive_by_datetime", "arrival_deadline"): _aware_datetime,
                vol.Optional("sort", default="departure"): vol.In(
                    ("departure", "arrival", "duration")
                ),
                vol.Optional("walk_minutes"): vol.All(vol.Coerce(int), vol.Range(min=0, max=180)),
                vol.Optional("alternative_to"): cv.string,
            },
        ),
        "get_schedule_changes": (
            get_schedule_changes,
            {
                **_PROFILE,
                vol.Optional("direction"): vol.In(("forward", "reverse")),
                vol.Optional("cursor", default=0): vol.All(vol.Coerce(int), vol.Range(min=0)),
                vol.Optional("limit", default=50): vol.All(
                    vol.Coerce(int), vol.Range(min=1, max=100)
                ),
                vol.Optional("since"): cv.datetime,
                vol.Optional("types"): vol.All(cv.ensure_list, [vol.In(EVENT_TYPES)]),
            },
        ),
        "get_operational_changes": (
            get_operational_changes,
            {
                **_PROFILE,
                vol.Optional("direction"): vol.In(("forward", "reverse")),
                vol.Optional("cursor", default=0): vol.All(vol.Coerce(int), vol.Range(min=0)),
                vol.Optional("limit", default=50): vol.All(
                    vol.Coerce(int), vol.Range(min=1, max=100)
                ),
                vol.Optional("types"): vol.All(cv.ensure_list, [vol.In(OPERATIONAL_EVENT_TYPES)]),
            },
        ),
    }
    for name, (handler, schema) in schemas.items():
        hass.services.async_register(
            DOMAIN,
            name,
            handler,
            schema=vol.Schema(schema),
            supports_response=SupportsResponse.ONLY,
        )
