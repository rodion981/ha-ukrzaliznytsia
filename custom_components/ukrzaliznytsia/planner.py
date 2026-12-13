"""Select and group direct journeys without Home Assistant dependencies."""

from collections.abc import Iterable, Mapping
from datetime import UTC, date, datetime, time, timedelta

from .model import Journey, JourneyGroup, Profile, Trip


def _instant(value: datetime) -> datetime:
    """Normalize aware datetimes, including DST folds, for elapsed time."""
    return value.astimezone(UTC) if value.utcoffset() is not None else value


def plan(
    trips: Iterable[Trip],
    profile: Profile,
    *,
    day: date,
    direction: str,
    ready_at: datetime | None = None,
    from_time: time | None = None,
    to_time: time | None = None,
    arrive_by: time | None = None,
    arrive_by_datetime: datetime | None = None,
    sort: str = "departure",
    walk_minutes: int | None = None,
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
    if sort not in ("departure", "arrival", "duration"):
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
    threshold = (
        _instant(ready_at) + timedelta(minutes=walk + profile.buffer_minutes)
        if ready_at is not None
        else None
    )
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
            if threshold is not None and _instant(departure) < threshold:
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

    def key(journey: Journey) -> tuple:
        departure = _instant(journey.boarding.departure)
        arrival = _instant(journey.expected_arrival or journey.arrival.arrival)
        primary = {
            "departure": departure,
            "arrival": arrival,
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
        result.append(JourneyGroup(trip, journeys, journeys[0], sort))
    return tuple(sorted(result, key=lambda group: (key(group.recommended), group.trip.instance_id)))
