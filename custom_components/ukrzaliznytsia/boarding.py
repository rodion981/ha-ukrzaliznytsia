"""Provider-independent boarding choices projected from validated journey pairs."""

from datetime import UTC, datetime

from .model import JourneyGroup, Profile
from .planner import leave_at


def arrival_attributes(trip, leg, operations, now):
    if not operations or not (reading := operations.observations_for(trip, leg.arrival, now)):
        return {}
    attrs = reading.attributes(now)
    if attrs.get("expected_arrival") and reading.expected_arrival.astimezone(
        UTC
    ) < leg.boarding.departure.astimezone(UTC):
        attrs.update(
            expected_arrival=None, delay_minutes=None, forecast_rejection="before_departure"
        )
    return attrs


def arrival_option(trip, leg, operations, now):
    stop = leg.arrival
    result = {
        "station_id": stop.station_id,
        "station": stop.station_name or stop.station_id,
        "sequence": stop.sequence,
        "arrival_time": stop.arrival.isoformat(),
    }
    result.update(arrival_attributes(trip, leg, operations, now))
    return result


def boarding_options(
    group: JourneyGroup,
    profile: Profile,
    operations,
    now: datetime,
    *,
    walk_minutes=None,
    station_walk_minutes=None,
    allowed=None,
):
    """Keep each alighting call attached to exactly the boarding calls that precede it."""
    trip = group.trip
    cancelled = bool(operations and operations.cancellations((trip,), now))
    options = {}
    instant = now.astimezone(UTC)
    for leg in group.journeys:
        boarding = leg.boarding
        if boarding.sequence not in options:
            walk = profile.walking_minutes(boarding.station_id, walk_minutes, station_walk_minutes)
            latest = leave_at(profile, boarding, walk_minutes, station_walk_minutes)
            reachable = instant <= latest.astimezone(UTC)
            reason = None
            if cancelled:
                reason = "cancelled"
            elif boarding.departure.astimezone(UTC) < instant:
                reason = "departed"
            elif not reachable:
                reason = "insufficient_time"
            elif allowed is not None and boarding.sequence not in allowed:
                reason = "no_arrival_before_deadline"
            options[boarding.sequence] = {
                "station_id": boarding.station_id,
                "station": boarding.station_name or boarding.station_id,
                "sequence": boarding.sequence,
                "planned_departure": boarding.departure.isoformat(),
                "walk_minutes": walk,
                "buffer_minutes": profile.buffer_minutes,
                "walking_time": walk + profile.buffer_minutes,
                "leave_at": latest.isoformat(),
                "reachable": reachable,
                "available": reason is None,
                "reason": reason,
                "arrival_options": [],
            }
        arrival = arrival_option(trip, leg, operations, now)
        if allowed is not None:
            arrival["meets_deadline"] = leg.arrival.sequence in allowed.get(boarding.sequence, ())
        options[boarding.sequence]["arrival_options"].append(arrival)
    return list(options.values())


def option_fields(options, selected, *, limit=None):
    truncated = False
    if limit and sum(len(o["arrival_options"]) for o in options) > limit:
        # Preserve the selected pair and at least one alighting call per boarding first.
        primary = selected.boarding.sequence
        ordered = sorted(options, key=lambda o: (o["sequence"] != primary, not o["available"]))[
            :limit
        ]
        remaining = limit - len(ordered)
        kept = {}
        for option in ordered:
            calls = option["arrival_options"]
            size = min(remaining + 1, len(calls))
            remaining -= size - 1
            chosen = calls[:size]
            if option["sequence"] == primary and all(
                a["sequence"] != selected.arrival.sequence for a in chosen
            ):
                chosen[-1] = next(a for a in calls if a["sequence"] == selected.arrival.sequence)
            kept[option["sequence"]] = {**option, "arrival_options": chosen}
        options = [kept[o["sequence"]] for o in options if o["sequence"] in kept]
        truncated = True
    return {
        "boarding_options_version": 1,
        **({"options_truncated": True} if truncated else {}),
        "boarding_options": options,
        "selected_boarding_sequence": selected.boarding.sequence,
        "selected_arrival_sequence": selected.arrival.sequence,
    }
