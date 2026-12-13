"""Select and group direct journeys without Home Assistant dependencies."""

from collections.abc import Iterable, Mapping
from datetime import UTC, date, datetime, time, timedelta

from .model import Journey, JourneyGroup, Profile, StopTime, Trip


def _instant(value: datetime) -> datetime:
    """Normalize aware datetimes, including DST folds, for elapsed time."""
    return value.astimezone(UTC) if value.utcoffset() is not None else value


def leave_at(profile: Profile, boarding: StopTime, walk_minutes=None, station_walk_minutes=None):
    """Latest departure from the user's starting point, in the stop timezone."""
    minutes = profile.walking_minutes(boarding.station_id, walk_minutes, station_walk_minutes)
    point = boarding.departure
    latest = _instant(point) - timedelta(minutes=minutes + profile.buffer_minutes)
    return latest.astimezone(point.tzinfo) if point.utcoffset() is not None else latest


def plan(
    trips: Iterable[Trip],
    profile: Profile,
    *,
    day: date,
    direction: str,
    ready_at: datetime | None = None,
    depart_after: datetime | None = None,
    from_time: time | None = None,
    to_time: time | None = None,
    arrive_by: time | None = None,
    arrive_by_datetime: datetime | None = None,
    sort: str = "departure",
    walk_minutes: int | None = None,
    station_walk_minutes: Mapping[str, int] | None = None,
    excluded: frozenset[str] = frozenset(),
    expected_arrivals: Mapping[tuple[str, int], datetime] | None = None,
) -> tuple[JourneyGroup, ...]:
    """Return one group per instance, with every valid boarding/alighting pair.

    ``day`` is the local boarding date, regardless of trip service date. A
    crossing-midnight window includes the early and late parts of that date.
    The start is inclusive and the end is exclusive. The arrival deadline is
    inclusive on the boarding date, unless an absolute deadline is provided.
    All datetimes must consistently be aware or consistently naive.
    """
    if direction not in ("forward", "reverse"):
        raise ValueError("direction must be forward or reverse")
    if direction == "reverse" and not profile.reverse:
        raise ValueError("reverse direction is disabled")
    if sort not in ("departure", "arrival", "duration", "earliest_arrival"):
        raise ValueError("invalid sort")
    if arrive_by is not None and arrive_by_datetime is not None:
        raise ValueError("arrive_by and arrive_by_datetime are mutually exclusive")
    if arrive_by_datetime is not None and arrive_by_datetime.utcoffset() is None:
        raise ValueError("arrive_by_datetime must include a UTC offset")
    walk = profile.walk_minutes if walk_minutes is None else walk_minutes
    if walk < 0 or profile.buffer_minutes < 0:
        raise ValueError("walk and buffer minutes must be nonnegative")
    if any(
        value is not None and value.tzinfo is not None for value in (from_time, to_time, arrive_by)
    ):
        raise ValueError("time bounds must be local, without timezone")
    origins, destinations = (
        (profile.origins, profile.destinations)
        if direction == "forward"
        else (profile.destinations, profile.origins)
    )
    origin_rank = {station: index for index, station in reversed(tuple(enumerate(origins)))}
    dest_rank = {station: index for index, station in reversed(tuple(enumerate(destinations)))}
    if station_walk_minutes and any(
        type(v) is not int or v < 0 for v in station_walk_minutes.values()
    ):
        raise ValueError("invalid station walking time")
    grouped: dict[str, tuple[Trip, dict[tuple, Journey]]] = {}
    for trip in trips:
        if trip.instance_id in excluded:
            continue
        for boarding in trip.stops:
            departure = boarding.departure
            if (
                not boarding.pickup
                or boarding.station_id not in origin_rank
                or departure is None
                or departure.date() != day
                or (depart_after is not None and _instant(departure) < _instant(depart_after))
            ):
                continue
            local_departure = departure.time().replace(tzinfo=None)
            if from_time is not None and to_time is not None and from_time > to_time:
                if to_time <= local_departure < from_time:
                    continue
            elif (from_time is not None and local_departure < from_time) or (
                to_time is not None and local_departure >= to_time
            ):
                continue
            if ready_at is not None and _instant(ready_at) > _instant(
                leave_at(profile, boarding, walk_minutes, station_walk_minutes)
            ):
                continue
            deadline = arrive_by_datetime
            if arrive_by is not None:
                deadline = datetime.combine(day, arrive_by, departure.tzinfo)
                if deadline.utcoffset() is not None:
                    local = deadline.astimezone(UTC).astimezone(deadline.tzinfo)
                    if local.replace(tzinfo=None) != deadline.replace(tzinfo=None):
                        # A skipped wall time cannot define a local deadline on this date.
                        continue
            for arrival in trip.stops:
                if (
                    not arrival.dropoff
                    or arrival.station_id not in dest_rank
                    or arrival.sequence <= boarding.sequence
                    or arrival.arrival is None
                ):
                    continue
                expected = (expected_arrivals or {}).get((trip.instance_id, arrival.sequence))
                if expected is not None and _instant(expected) < _instant(departure):
                    expected = None
                if deadline is not None and _instant(expected or arrival.arrival) > _instant(
                    deadline
                ):
                    continue
                elapsed = (_instant(arrival.arrival) - _instant(departure)).total_seconds()
                if elapsed < 0:
                    continue
                journey = Journey(boarding, arrival, elapsed, expected)
                _, pairs = grouped.setdefault(trip.instance_id, (trip, {}))
                pairs.setdefault((boarding.sequence, arrival.sequence), journey)

    return _rank(grouped, sort, origin_rank, dest_rank)


def merge_groups(groups: Iterable[JourneyGroup], profile: Profile, direction: str, sort: str):
    """Combine adjacent boarding dates without combining conflicting trip versions."""
    grouped = {}
    for group in groups:
        trip, pairs = grouped.setdefault(group.trip.instance_id, (group.trip, {}))
        if trip != group.trip:
            continue
        for leg in group.journeys:
            pairs.setdefault((leg.boarding.sequence, leg.arrival.sequence), leg)
    a, b = profile.origins, profile.destinations
    if direction == "reverse":
        a, b = b, a
    return _rank(grouped, sort, {v: i for i, v in enumerate(a)}, {v: i for i, v in enumerate(b)})


def _rank(grouped, sort, origin_rank, dest_rank):
    def key(journey: Journey) -> tuple:
        departure = _instant(journey.boarding.departure)
        arrival = _instant(journey.expected_arrival or journey.arrival.arrival)
        primary = {
            "departure": departure,
            "arrival": arrival,
            "earliest_arrival": (arrival, departure),
            "duration": (arrival - departure).total_seconds(),
        }[sort]
        return (
            primary,
            origin_rank[journey.boarding.station_id],
            dest_rank[journey.arrival.station_id],
            departure,
            arrival,
            journey.boarding.sequence,
            journey.arrival.sequence,
        )

    result = []
    for trip, pairs in grouped.values():
        journeys = tuple(sorted(pairs.values(), key=key))
        result.append(
            JourneyGroup(
                trip, journeys, journeys[0], "arrival" if sort == "earliest_arrival" else sort
            )
        )
    return tuple(sorted(result, key=lambda group: (key(group.recommended), group.trip.instance_id)))
