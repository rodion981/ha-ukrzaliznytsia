"""Persistent, transactional journal for complete timetable observations."""

import asyncio
import json
from copy import deepcopy
from datetime import UTC, date, datetime


class Journal:
    """A single profile's snapshots and bounded history.

    Records map stable train instance IDs to JSON objects containing ``number``,
    ``departure``, ``arrival`` and ``stops``. Dates in departure/arrival should
    be ISO 8601 strings. Callers supply only validated complete observations.
    One instance owns a save callback and serializes all of its updates.
    """

    def __init__(self, profile_id, save, *, state=None, limit=300):
        if limit < 1:
            raise ValueError("limit must be positive")
        self.profile_id = profile_id
        self._save = save
        self._limit = limit
        self._lock = asyncio.Lock()
        self._state = (
            deepcopy(state)
            if state is not None
            else {
                "version": 1,
                "profile_id": profile_id,
                "cursor": 0,
                "snapshots": {},
                "pending": {},
                "journal": [],
            }
        )
        if self._state.get("version") != 1 or self._state.get("profile_id") != profile_id:
            raise ValueError("journal version or profile does not match")
        json.dumps(self._state, allow_nan=False)

    def to_dict(self):
        return deepcopy(self._state)

    def changes(self, after=0, limit=50):
        if after < 0 or limit < 1:
            raise ValueError("invalid cursor or limit")
        return tuple(
            deepcopy(event) for event in self._state["journal"] if event["cursor"] > after
        )[:limit]

    async def observe(
        self,
        direction,
        day,
        records,
        *,
        complete=True,
        active_days=None,
        detected_at=None,
        source_url=None,
        confirmed_missing=None,
        preserve_missing=False,
    ):
        """Commit an observation and return newly recorded changes after save.

        Incomplete input never affects the comparison baseline or pending
        removals. active_days prunes snapshots in every direction independently
        of completeness. Removed trains require two complete observations.
        preserve_missing keeps earlier corroboration for still-missing IDs while
        an independent confirmation scan is unfinished.
        """
        day = day.isoformat() if isinstance(day, date) else date.fromisoformat(day).isoformat()
        if not direction:
            raise ValueError("direction is required")
        days = (
            None
            if active_days is None
            else {
                item.isoformat() if isinstance(item, date) else date.fromisoformat(item).isoformat()
                for item in active_days
            }
        )
        if days is not None and complete and day not in days:
            raise ValueError("complete observation day must be active")
        if detected_at is None:
            detected_at = datetime.now(UTC).isoformat()
        elif isinstance(detected_at, datetime):
            detected_at = detected_at.isoformat()
        async with self._lock:
            candidate = deepcopy(self._state)
            if days is not None:
                for collection in (
                    candidate["snapshots"],
                    candidate["pending"],
                    candidate.get("corroborated_pending", {}),
                ):
                    for scoped in collection.values():
                        for old_day in list(scoped):
                            if old_day not in days:
                                del scoped[old_day]
            events = []
            if complete:
                incoming = deepcopy(records)
                if not isinstance(incoming, dict) or any(
                    not isinstance(key, str) or not isinstance(value, dict)
                    for key, value in incoming.items()
                ):
                    raise ValueError("records must map string IDs to objects")
                json.dumps(incoming, allow_nan=False)
                snapshots = candidate["snapshots"].setdefault(direction, {})
                pending = candidate["pending"].setdefault(direction, {})
                corroborated = candidate.setdefault("corroborated_pending", {}).setdefault(
                    direction, {}
                )
                if day not in snapshots:
                    snapshots[day] = incoming
                    pending[day] = []
                    corroborated[day] = []
                else:
                    old = snapshots[day]
                    missing = set(old) - set(incoming)
                    eligible = (
                        missing if confirmed_missing is None else missing & set(confirmed_missing)
                    )
                    prior = pending if confirmed_missing is None else corroborated
                    confirmed = eligible & set(prior.get(day, []))
                    effective = dict(incoming)
                    for key in missing - confirmed:
                        effective[key] = old[key]

                    def emit(event_type, train_number, previous, new, **context):
                        candidate["cursor"] += 1
                        event = {
                            "change_id": f"{self.profile_id}:{candidate['cursor']}",
                            "cursor": candidate["cursor"],
                            "profile_id": self.profile_id,
                            "direction": direction,
                            "event_type": event_type,
                            "train_number": train_number,
                            "previous": deepcopy(previous),
                            "new": deepcopy(new),
                            "detected_at": detected_at,
                            "effective_from": day,
                            "source_url": source_url,
                            "confidence": "planned",
                            **context,
                        }
                        if event_type == "departure_changed":
                            event["new_departure"] = new
                        events.append(event)

                    for key in sorted(set(effective) - set(old)):
                        record = effective[key]
                        emit(
                            "added",
                            record.get("number"),
                            None,
                            record,
                            source_trip_id=record.get("source_trip_id"),
                        )
                    for key in sorted(confirmed):
                        record = old[key]
                        emit(
                            "removed",
                            record.get("number"),
                            record,
                            None,
                            source_trip_id=record.get("source_trip_id"),
                        )
                    for key in sorted(set(old) & set(incoming)):
                        before, after = old[key], incoming[key]
                        for field, event_type in (
                            ("departure", "departure_changed"),
                            ("arrival", "arrival_changed"),
                            ("stops", "stops_changed"),
                            ("calendar", "calendar_changed"),
                        ):
                            has_options = bool(before.get("options")) and bool(after.get("options"))
                            if field in ("departure", "arrival") and has_options:
                                station_field = "board" if field == "departure" else "alight"
                                for station_id, sequence, left, right in _matched_station_times(
                                    before, after, station_field, field
                                ):
                                    if len(left) == len(right) == 1 and left != right:
                                        context = {"station_id": station_id}
                                        if sequence is not None:
                                            context["station_sequence"] = sequence
                                        emit(
                                            event_type,
                                            after.get("number"),
                                            next(iter(left)),
                                            next(iter(right)),
                                            source_trip_id=after.get("source_trip_id"),
                                            **context,
                                        )
                            elif before.get(field) != after.get(field):
                                emit(
                                    event_type,
                                    after.get("number"),
                                    before.get(field),
                                    after.get(field),
                                    source_trip_id=after.get("source_trip_id"),
                                )
                    for kind in ("first", "last"):
                        before, after = _extreme(old, kind), _extreme(effective, kind)
                        if before[0] and after[0] and before[1] != after[1]:
                            emit(f"{kind}_changed", None, before[1], after[1])
                    old_count, old_gap = _frequency(old)
                    new_count, new_gap = _frequency(effective)
                    if old_count is not None and new_count is not None:
                        if old_count != new_count:
                            emit("frequency_changed", None, old_count, new_count)
                        if old_gap != new_gap:
                            emit("gap_changed", None, old_gap, new_gap)
                        if bool(old_count) != bool(new_count) and any(
                            record.get("window_configured")
                            for record in (*old.values(), *effective.values())
                        ):
                            emit("window_access_changed", None, bool(old_count), bool(new_count))
                    snapshots[day] = effective
                    retained = (
                        set(corroborated.get(day, [])) & missing
                        if preserve_missing and confirmed_missing is not None
                        else set()
                    )
                    next_pending = (eligible | retained) - confirmed
                    pending[day] = sorted(next_pending)
                    corroborated[day] = (
                        sorted(next_pending) if confirmed_missing is not None else []
                    )
                    candidate["journal"].extend(events)
                    candidate["journal"] = candidate["journal"][-self._limit :]
            if candidate != self._state:
                json.dumps(candidate, allow_nan=False)
                await self._save(deepcopy(candidate))
                self._state = candidate
            return tuple(deepcopy(events))


def _station_times(record, station_field, time_field):
    result = {}
    for leg in record.get("options", []):
        if leg.get(station_field) and leg.get(time_field):
            sequence_field = "board_sequence" if station_field == "board" else "arrival_sequence"
            result.setdefault(leg[station_field], {}).setdefault(
                leg.get(sequence_field), set()
            ).add(leg[time_field])
    return result


def _matched_station_times(before, after, station_field, time_field):
    old = _station_times(before, station_field, time_field)
    current = _station_times(after, station_field, time_field)
    for station in sorted(old.keys() & current.keys()):
        left, right = old[station], current[station]
        if len(left) == len(right) == 1:
            # A unique station still matches when a preceding stop is inserted.
            sequence, times = next(iter(right.items()))
            yield station, sequence, next(iter(left.values())), times
        else:
            for sequence in sorted((left.keys() & right.keys()) - {None}):
                yield station, sequence, left[sequence], right[sequence]


def _extreme(records, kind):
    """Return a stable aggregate where all departures can be compared."""
    candidates = []
    for key, record in records.items():
        legs = record.get("visible_options", record.get("options") or [record])
        for leg in legs:
            value = leg.get("departure")
            if not isinstance(value, str):
                return False, None
            try:
                parsed = datetime.fromisoformat(value)
            except ValueError:
                return False, None
            if parsed.utcoffset() is None:
                return False, None
            candidates.append((parsed.astimezone(UTC), key, value, record.get("number")))
    if not candidates:
        return True, None
    _, key, departure, number = (min if kind == "first" else max)(candidates)
    return True, {"instance_id": key, "number": number, "departure": departure}


def _frequency(records):
    """Count unique trains and detect the longest gap over 90 minutes."""
    departures = []
    for key, record in records.items():
        if record.get("visible_options") == []:
            continue
        valid, first = _extreme({key: record}, "first")
        if not valid or first is None:
            return None, None
        departures.append(datetime.fromisoformat(first["departure"]))
    ordered = sorted(departures, key=lambda item: item.astimezone(UTC))
    longest = None
    for start, end in zip(ordered, ordered[1:]):
        minutes = int((end.astimezone(UTC) - start.astimezone(UTC)).total_seconds() / 60)
        if minutes >= 90 and (longest is None or minutes > longest["minutes"]):
            longest = {"start": start.isoformat(), "end": end.isoformat(), "minutes": minutes}
    return len(departures), longest
