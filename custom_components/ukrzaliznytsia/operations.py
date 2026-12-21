"""Conservative matching and normalization of operational observations."""

from __future__ import annotations

import re
from collections import Counter, defaultdict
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
_STOP_POINT_PREFIX = re.compile(r"^\s*з\s*\.\s*п\s*\.\s*")
_APOSTROPHES = str.maketrans({"’": "'", "‘": "'", "ʼ": "'", "`": "'"})
_MAX_REJECTIONS_PER_TRAIN = 8
_MAX_DIAGNOSTIC_TRAINS = 200
_STATION_ALIASES = {
    "дніпро гол": "дніпро головний",
    "кривий ріг гол": "кривий ріг головний",
    "харків пас": "харків пасажирський",
    "київ пасажирський північна": "київ пас північна",
    "київ пас приміськ": "київ пас приміський",
    "київ пасажирський приміський": "київ пас приміський",
}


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
    forecast_source: str | None = None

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
            "operational_forecast_source": self.forecast_source,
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
    conflicted_keys: frozenset[tuple[str, int | None]]
    active_instances: frozenset[str]
    counts: dict[str, int]
    reasons: dict[str, int]
    by_number: dict[str, dict[str, int]]
    candidate_rejections: dict[str, list[dict]]


def _station(value: str | None) -> str:
    """Normalize matching keys only. Keep route qualifiers and named prefixes."""
    text = normalize("NFKC", value or "").casefold().translate(_APOSTROPHES)
    name = " ".join(re.findall(r"[^\W_]+", _STOP_POINT_PREFIX.sub("", text)))
    return _STATION_ALIASES.get(name, name)


def _route_evidence(names, planned_arrival):
    return {
        "origin": names[0][:160] if names[0] else None,
        "destination": names[1][:160] if names[1] else None,
        "normalized_origin": _station(names[0])[:160],
        "normalized_destination": _station(names[1])[:160],
        "planned_arrival": planned_arrival.isoformat() if planned_arrival else None,
    }


def _rejected_candidate(trip, row, reason, partial):
    first, last = trip.stops[0], trip.stops[-1]
    # These observations describe the rejection only. Never infer a reroute.
    origin = _station(row.origin)
    destination = _station(row.destination)
    changed = [
        name
        for name, actual, scheduled in (
            ("origin", origin, first.station_name),
            ("destination", destination, last.station_name),
        )
        if actual != _station(scheduled)
    ]
    return {
        "different_endpoints": changed,
        "terminal_time_matches": bool(
            last.arrival
            and row.planned_terminal
            and last.arrival.astimezone(KYIV).time() == row.planned_terminal
        ),
        "ordered_stops_in_schedule": any(
            origin
            and destination
            and origin == _station(stop.station_name)
            and any(destination == _station(end.station_name) for end in trip.stops[i + 1 :])
            for i, stop in enumerate(trip.stops[:-1])
        )
        if reason == "route_mismatch"
        else None,
        "instance_id": trip.instance_id,
        "source_trip_id": trip.source_trip_id,
        "service_date": trip.service_date.isoformat(),
        "reason": reason,
        "schedule_status": "partial" if partial else "complete_snapshot",
        "schedule": _route_evidence((first.station_name, last.station_name), last.arrival),
        "operational": {
            **_route_evidence((row.origin, row.destination), row.planned_terminal),
            "service_date": row.service_date.isoformat() if row.service_date else None,
        },
    }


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


def _match_reason(row: VezemoObservation, trip: Trip, published: datetime) -> tuple[str, bool]:
    start, end = trip.stops[0], trip.stops[-1]
    if not (
        _terminal_matches(
            row.origin,
            start.station_name,
            has_time=row.status != "cancelled" and row.planned_terminal is not None,
        )
        and _route_terminal_matches(row, end.station_name)
    ):
        return "route_mismatch", False
    if row.service_date is not None and row.service_date != trip.service_date:
        return "service_date_mismatch", False
    if row.status == "cancelled":
        return (
            ("number_date_ordered_route", True)
            if row.service_date is not None
            else ("service_date_missing", False)
        )
    if (
        start.departure is None
        or end.arrival is None
        or end.arrival.astimezone(KYIV).time() != row.planned_terminal
    ):
        return "terminal_time_mismatch", False
    if (
        row.terminal_delay is None
        or row.expected_terminal is None
        or not timedelta(0) < timedelta(minutes=row.terminal_delay) <= MAX_INFERRED_DELAY
    ):
        return "inconsistent_forecast", False
    terminal = _forecast(end.arrival, row.terminal_delay, row.expected_terminal)
    if terminal is None:
        return "inconsistent_forecast", False
    if not start.departure.astimezone(UTC) <= published <= terminal.astimezone(UTC):
        return "outside_active_window", False
    if row.service_date is not None:
        return "number_date_route_active_window", True
    if terminal.astimezone(UTC) - start.departure.astimezone(UTC) >= timedelta(days=1):
        return "outside_active_window", False
    return "number_route_terminal_active_window", True


def _route_terminal_matches(row: VezemoObservation, scheduled: str | None) -> bool:
    if _terminal_matches(row.destination, scheduled, has_time=False):
        return True
    # A heading without the platform qualifier needs positive evidence from the terminal row.
    return (
        row.planned_terminal is not None
        and _terminal_matches(row.destination, scheduled, has_time=True)
        and any(
            detail.terminal
            and detail.planned_arrival == row.planned_terminal
            and _terminal_matches(detail.station, scheduled, has_time=False)
            for detail in row.stop_evidence
        )
    )


def _terminal_conflict(row, end):
    checks = (row.planned_terminal, row.expected_terminal, row.terminal_delay)
    for detail in row.stop_evidence:
        same = _terminal_matches(detail.station, end.station_name, has_time=True)
        if detail.terminal and not same:
            return True
        if same and (
            detail.passed
            or any(
                value is not None and value != expected
                for value, expected in zip(
                    (detail.planned_arrival, detail.expected_arrival, detail.delay_minutes),
                    checks,
                    strict=True,
                )
            )
        ):
            return True
    return any(
        _terminal_matches(detail.station, end.station_name, has_time=True)
        and (
            detail.passed
            or (detail.planned_arrival, detail.expected_arrival, detail.delay_minutes) != checks
        )
        for detail in row.stops
    )


def _arrival(item, stop, expected, delay, source):
    return replace(
        item,
        station_id=stop.station_id,
        sequence=stop.sequence,
        planned_arrival=stop.arrival,
        expected_arrival=expected,
        expires_at=min(item.expires_at, expected.astimezone(UTC)),
        delay_minutes=delay,
        forecast_source=source,
    )


def match_observations(
    snapshot: VezemoSnapshot,
    trips: Iterable[Trip],
    now: datetime | None = None,
    *,
    partial_only: frozenset[str] = frozenset(),
) -> MatchResult:
    """Require a unique instance; an arrival prediction stays on its matched stop."""
    by_number = {}
    for trip in trips:
        if len(trip.stops) >= 2:
            by_number.setdefault(trip.number, {})[trip.instance_id] = trip
    by_key = {}
    invalid_keys = set()
    ambiguous_ids = set()
    reasons = Counter()
    by_train = defaultdict(Counter)
    rejected = {}
    received = snapshot.received_at if now is None else now
    relevant = expired = 0
    matched_rows = []
    active_instances = set()
    cancelled_instances = set()
    numbers_by_instance = {}
    routes_by_instance = {}
    ambiguous = unmatched = 0
    published = snapshot.published_at.astimezone(UTC)
    for row in snapshot.observations:

        def report(reason):
            reasons[reason] += 1
            if row.number in by_train or len(by_train) < _MAX_DIAGNOSTIC_TRAINS:
                by_train[row.number][reason] += 1

        def reject(trip, reason):
            if row.number in rejected or len(rejected) < _MAX_DIAGNOSTIC_TRAINS:
                items = rejected.setdefault(row.number, [])
                if len(items) < _MAX_REJECTIONS_PER_TRAIN:
                    entry = _rejected_candidate(trip, row, reason, trip.instance_id in partial_only)
                    if entry not in items:
                        items.append(entry)

        numbered = by_number.get(row.number, {})
        relevant += bool(numbered)
        outcomes = [(trip, *_match_reason(row, trip, published)) for trip in numbered.values()]
        for trip, reason, valid in outcomes:
            if not valid:
                reject(trip, reason)
        candidates = [(trip, reason) for trip, reason, valid in outcomes if valid]
        if len(candidates) != 1:
            ambiguous += len(candidates) > 1
            unmatched += not candidates
            if len(candidates) > 1:
                report("ambiguous_match")
                ambiguous_ids.update(trip.instance_id for trip, _ in candidates)
                for trip, _ in candidates:
                    reject(trip, "ambiguous_match")
            elif not numbered:
                report("no_candidate")
            else:
                for reason in sorted({reason for _, reason, _ in outcomes}):
                    report(reason)
            continue
        trip, reason = candidates[0]
        numbers_by_instance[trip.instance_id] = row.number
        routes_by_instance[trip.instance_id] = (trip, row)
        expires = published + FORECAST_TTL
        if row.status == "cancelled":
            cancelled_instances.add(trip.instance_id)
            terminal = trip.stops[-1].arrival
            if terminal is None or terminal.astimezone(UTC) < published:
                report("expired_observation")
                reject(trip, "expired_observation")
                continue
            if trip.instance_id in partial_only:
                report("cancellation_requires_complete_schedule")
                reject(trip, "cancellation_requires_complete_schedule")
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
            matched.append(observation)
        else:
            active_instances.add(trip.instance_id)
            end = trip.stops[-1]
            terminal_conflict = _terminal_conflict(row, end)
            if terminal_conflict:
                report("conflicting_terminal_forecast")
                reject(trip, "conflicting_terminal_forecast")
                invalid_keys.add((trip.instance_id, end.sequence))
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
                    report("station_mismatch")
                    continue
                stop = stops[0]
                if terminal_conflict and stop.sequence == end.sequence:
                    continue
                expected = _forecast(stop.arrival, reading.delay_minutes, reading.expected_arrival)
                if expected is None or expected.astimezone(UTC) <= published:
                    report("inconsistent_forecast")
                    continue
                matched.append(
                    _arrival(observation, stop, expected, reading.delay_minutes, "station")
                )
            if not terminal_conflict and not any(item.sequence == end.sequence for item in matched):
                expected = _forecast(end.arrival, row.terminal_delay, row.expected_terminal)
                matched.append(
                    _arrival(observation, end, expected, row.terminal_delay, "terminal_header")
                )
            if not matched:
                report("missing_station_forecast")
                reject(trip, "missing_station_forecast")
        if matched and all(item.expires_at <= received for item in matched):
            reject(trip, "expired_observation")
        matched_rows.append({item.key for item in matched})
        for item in matched:
            if item.expires_at <= received:
                expired += item.expected_arrival is not None
                report("expired_observation")
            previous = by_key.setdefault(item.key, item)
            if replace(previous, forecast_source=item.forecast_source) != item:
                invalid_keys.add(item.key)
                report("conflicting_forecast")
                reject(trip, "conflicting_forecast")
    conflicts = active_instances & cancelled_instances
    if conflicts:
        reasons["conflicting_status"] += len(conflicts)
        for identifier in conflicts:
            number = numbers_by_instance[identifier]
            if number in by_train or len(by_train) < _MAX_DIAGNOSTIC_TRAINS:
                by_train[number]["conflicting_status"] += 1
            if number in rejected or len(rejected) < _MAX_DIAGNOSTIC_TRAINS:
                entries = rejected.setdefault(number, [])
                if len(entries) < _MAX_REJECTIONS_PER_TRAIN:
                    trip, row = routes_by_instance[identifier]
                    entries.append(
                        _rejected_candidate(
                            trip, row, "conflicting_status", identifier in partial_only
                        )
                    )
    invalid_instances = conflicts | ambiguous_ids
    accepted = tuple(
        item
        for key, item in by_key.items()
        if key not in invalid_keys
        and key[0] not in invalid_instances
        and item.expires_at > received
    )
    accepted_keys = {item.key for item in accepted}
    return MatchResult(
        accepted,
        ambiguous,
        unmatched,
        frozenset(invalid_instances),
        frozenset(invalid_keys),
        frozenset(active_instances - invalid_instances),
        {
            "received_observations": len(snapshot.observations),
            "relevant_observations": relevant,
            "irrelevant_observations": len(snapshot.observations) - relevant,
            "rejected_observations": relevant
            - sum(bool(keys & accepted_keys) for keys in matched_rows),
            "matched_trips": len({item.instance_id for item in accepted}),
            "matched_station_forecasts": sum(
                item.expected_arrival is not None for item in accepted
            ),
            "expired_forecasts": expired,
        },
        dict(reasons),
        {number: dict(values) for number, values in by_train.items()},
        rejected,
    )
