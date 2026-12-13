"""Conservative matching and normalization of operational observations."""

from __future__ import annotations

import re
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, timedelta
from enum import StrEnum
from typing import TYPE_CHECKING
from unicodedata import normalize

from .source_parser import KYIV

if TYPE_CHECKING:
    from collections.abc import Iterable

    from .model import Trip
    from .vezemo import VezemoObservation, VezemoSnapshot


VEZEMO_URL = "https://uz-vezemo.uz.gov.ua/suburban-delayform"
FORECAST_TTL = timedelta(minutes=45)
# Never infer which service day an exceptionally long or unbounded trajectory represents.
MAX_INFERRED_DELAY = timedelta(hours=6)


class OperationalStatus(StrEnum):
    UNKNOWN = "unknown"
    ON_TIME = "on_time"
    DELAYED = "delayed"
    CANCELLED = "cancelled"
    PARTIALLY_CANCELLED = "partially_cancelled"
    ADDITIONAL = "additional"
    REROUTED = "rerouted"
    STALE = "stale"


@dataclass(frozen=True)
class OperationalObservation:
    instance_id: str
    number: str
    service_date: date
    route: tuple[str, str]
    status: OperationalStatus
    published_at: datetime
    received_at: datetime
    expires_at: datetime
    match_reason: str
    station_id: str | None = None
    sequence: int | None = None
    planned_arrival: datetime | None = None
    expected_arrival: datetime | None = None
    actual_arrival: datetime | None = None
    delay_minutes: int | None = None
    source_url: str = VEZEMO_URL

    @property
    def key(self) -> tuple[str, int | None]:
        return self.instance_id, self.sequence

    def attributes(self, now: datetime) -> dict:
        fresh = now < self.expires_at
        return {
            "operational_status": self.status if fresh else OperationalStatus.STALE,
            "delay_minutes": self.delay_minutes if fresh else None,
            "expected_arrival": self.expected_arrival.isoformat()
            if fresh and self.expected_arrival
            else None,
            "operational_source_url": self.source_url,
            "operational_published_at": self.published_at.isoformat(),
            "operational_received_at": self.received_at.isoformat(),
            "operational_expires_at": self.expires_at.isoformat(),
            "operational_match": self.match_reason,
            "operational_match_confidence": "inferred"
            if self.match_reason.endswith("terminal_active_window")
            else "dated",
        }


@dataclass(frozen=True)
class MatchResult:
    observations: tuple[OperationalObservation, ...]
    ambiguous: int
    unmatched: int
    conflicted_instances: frozenset[str]
    active_instances: frozenset[str]


def _station(value: str | None) -> str:
    return " ".join(re.findall(r"[^\W_]+", normalize("NFKC", value or "").casefold()))


def _terminal_matches(label: str, scheduled: str | None, *, has_time: bool) -> bool:
    left, right = _station(label), _station(scheduled)
    if not left or not right:
        return False
    if left == right:
        return True
    # The UI sometimes abbreviates the terminal without naming the actual stop.
    return (
        has_time
        and left == "київ пас"
        and right
        in {
            "київ пас приміськ",
            "київ пас приміський",
            "київ пас північна",
            "київ пасажирський",
        }
    )


def cancellation_matches(item: OperationalObservation, trip: Trip) -> bool:
    return (
        item.number == trip.number
        and item.service_date == trip.service_date
        and len(trip.stops) >= 2
        and _terminal_matches(item.route[0], trip.stops[0].station_name, has_time=False)
        and _terminal_matches(item.route[1], trip.stops[-1].station_name, has_time=False)
    )


def _forecast(planned: datetime, delay: int, clock) -> datetime | None:
    expected = (planned.astimezone(UTC) + timedelta(minutes=delay)).astimezone(KYIV)
    return expected if expected.time() == clock else None


def _match_reason(row: VezemoObservation, trip: Trip, published: datetime) -> str | None:
    start, end = trip.stops[0], trip.stops[-1]
    if not (
        _terminal_matches(row.origin, start.station_name, has_time=False)
        and _terminal_matches(
            row.destination, end.station_name, has_time=row.planned_terminal is not None
        )
    ):
        return None
    if row.status == "cancelled":
        return "number_date_ordered_route" if row.service_date == trip.service_date else None
    if (
        start.departure is None
        or end.arrival is None
        or end.arrival.astimezone(KYIV).time() != row.planned_terminal
        or row.terminal_delay is None
        or row.expected_terminal is None
        or not timedelta(0) < timedelta(minutes=row.terminal_delay) <= MAX_INFERRED_DELAY
    ):
        return None
    terminal = _forecast(end.arrival, row.terminal_delay, row.expected_terminal)
    if terminal is None or not start.departure.astimezone(UTC) <= published <= terminal.astimezone(
        UTC
    ):
        return None
    if row.service_date is not None:
        return "number_date_route_active_window" if row.service_date == trip.service_date else None
    if terminal.astimezone(UTC) - start.departure.astimezone(UTC) >= timedelta(days=1):
        return None
    return "number_route_terminal_active_window"


def match_observations(snapshot: VezemoSnapshot, trips: Iterable[Trip]) -> MatchResult:
    """Require a unique instance; an arrival prediction stays on its matched stop."""
    by_number = {}
    for trip in trips:
        if len(trip.stops) >= 2:
            by_number.setdefault(trip.number, {})[trip.instance_id] = trip
    by_key = {}
    invalid_keys = set()
    conflicts = set()
    active_instances = set()
    cancelled_instances = set()
    ambiguous = unmatched = 0
    published = snapshot.published_at.astimezone(UTC)
    for row in snapshot.observations:
        candidates = [
            (trip, reason)
            for trip in by_number.get(row.number, {}).values()
            if (reason := _match_reason(row, trip, published))
        ]
        if len(candidates) != 1:
            ambiguous += len(candidates) > 1
            unmatched += not candidates
            continue
        trip, reason = candidates[0]
        expires = published + FORECAST_TTL
        if row.status == "cancelled":
            terminal = trip.stops[-1].arrival
            if terminal is None or terminal.astimezone(UTC) < published:
                continue
            expires = min(terminal.astimezone(UTC), published + timedelta(days=2))
        observation = OperationalObservation(
            trip.instance_id,
            trip.number,
            trip.service_date,
            (row.origin, row.destination),
            OperationalStatus(row.status),
            published,
            snapshot.received_at,
            expires,
            reason,
        )
        matched = []
        if row.status == "cancelled":
            cancelled_instances.add(trip.instance_id)
            matched.append(observation)
        else:
            active_instances.add(trip.instance_id)
            for reading in row.stops:
                if reading.passed or not 0 < reading.delay_minutes <= 360:
                    continue
                stops = [
                    stop
                    for stop in trip.stops
                    if stop.arrival
                    and _station(stop.station_name) == _station(reading.station)
                    and stop.arrival.astimezone(KYIV).time() == reading.planned_arrival
                ]
                if len(stops) != 1:
                    continue
                stop = stops[0]
                expected = _forecast(stop.arrival, reading.delay_minutes, reading.expected_arrival)
                if expected is None or expected.astimezone(UTC) <= published:
                    continue
                matched.append(
                    replace(
                        observation,
                        station_id=stop.station_id,
                        sequence=stop.sequence,
                        planned_arrival=stop.arrival,
                        expected_arrival=expected,
                        expires_at=min(expires, expected.astimezone(UTC)),
                        delay_minutes=reading.delay_minutes,
                    )
                )
        for item in matched:
            previous = by_key.setdefault(item.key, item)
            if previous != item:
                invalid_keys.add(item.key)
    conflicts = active_instances & cancelled_instances
    return MatchResult(
        tuple(
            item
            for key, item in by_key.items()
            if key not in invalid_keys and key[0] not in conflicts
        ),
        ambiguous + len(conflicts) + len(invalid_keys),
        unmatched,
        frozenset(conflicts | {key[0] for key in invalid_keys}),
        frozenset(active_instances - conflicts),
    )
