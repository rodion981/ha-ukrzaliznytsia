"""Profile updates, persisted timetable fallback, and change publication."""

import asyncio
import logging
from collections import Counter
from copy import deepcopy
from datetime import UTC, date, datetime, time, timedelta
from uuid import uuid4

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util.json import load_json

from .client import RequestAllowance, TimetableClient, expand_stations, request_budget
from .const import DEFAULT_HORIZON, DEFAULT_INTERVAL, DOMAIN, EVENT_TYPES, SOURCE_URL
from .journal import Journal
from .model import Profile, StopTime, Trip
from .planner import merge_groups, plan
from .source_parser import KYIV

_LOGGER = logging.getLogger(__name__)
_NEAR_DAYS = 3
_FAR_BATCH = 3


async def _stage_only(_journal: dict) -> None:
    """Scope observations are persisted together with their timetable at commit."""


def _midnight_reserve(now: datetime, profile: Profile, queue_size: int, remaining: int) -> int:
    """Leave room for the incoming date only when a full current round still fits."""
    if now.hour != 23 or not queue_size:
        return 0
    width = min(len(profile.origins), len(profile.destinations))
    return width if remaining > width * (queue_size + 1) else 0


def _record_keys(trips: list[Trip], baseline: dict) -> list[str]:
    """Reuse known instances before inferring an unambiguous numbered revision."""
    numbers = Counter(trip.number for trip in trips)
    old_numbers = Counter(record.get("number") for record in baseline.values())
    source_ids = Counter(trip.source_trip_id for trip in trips)
    old_source_ids = Counter(record.get("source_trip_id") for record in baseline.values())
    by_instance = {
        value["instance_id"]: key for key, value in baseline.items() if value.get("instance_id")
    }
    by_source = {
        value["source_trip_id"]: key
        for key, value in baseline.items()
        if value.get("source_trip_id") and old_source_ids[value["source_trip_id"]] == 1
    }
    by_number = {
        value.get("number"): key
        for key, value in baseline.items()
        if old_numbers[value.get("number")] == 1
    }
    keys = {}
    for index, trip in enumerate(trips):
        legacy = f"{trip.number}:{trip.instance_id}"
        if (
            trip.instance_id in by_instance
            and baseline[by_instance[trip.instance_id]].get("number") == trip.number
        ):
            keys[index] = by_instance[trip.instance_id]
        elif legacy in baseline:
            keys[index] = legacy
    used = set(keys.values())
    for index, trip in enumerate(trips):
        if index in keys:
            continue
        candidate = by_source.get(trip.source_trip_id)
        if (
            candidate
            and candidate not in used
            and source_ids[trip.source_trip_id] == 1
            and baseline[candidate].get("number") == trip.number
        ):
            keys[index] = candidate
            used.add(candidate)
    for index, trip in enumerate(trips):
        if index in keys:
            continue
        candidate = by_number.get(trip.number) if numbers[trip.number] == 1 else None
        if candidate:
            # A reused number with different terminals is not evidence of continuity.
            stops = baseline[candidate].get("stops")
            if (
                stops
                and trip.stops
                and (stops[0], stops[-1])
                != (
                    trip.stops[0].station_id,
                    trip.stops[-1].station_id,
                )
            ):
                candidate = None
        if not candidate or candidate in used:
            candidate = (
                trip.number
                if numbers[trip.number] == 1 and trip.number not in baseline
                else f"{trip.number}:{trip.instance_id}"
            )
        keys[index] = candidate
        used.add(candidate)
    return [keys[index] for index in range(len(trips))]


def _dump_trip(trip: Trip) -> dict:
    return {
        "instance_id": trip.instance_id,
        "source_trip_id": trip.source_trip_id,
        "number": trip.number,
        "service_date": trip.service_date.isoformat(),
        "valid_from": trip.valid_from.isoformat() if trip.valid_from else None,
        "valid_until": trip.valid_until.isoformat() if trip.valid_until else None,
        "operating_days": trip.operating_days,
        "stops": [
            {
                "station_id": stop.station_id,
                "station_name": stop.station_name,
                "sequence": stop.sequence,
                "arrival": stop.arrival.isoformat() if stop.arrival else None,
                "departure": stop.departure.isoformat() if stop.departure else None,
                "pickup": stop.pickup,
                "dropoff": stop.dropoff,
            }
            for stop in trip.stops
        ],
    }


def _load_trip(raw: dict) -> Trip:
    def timestamp(value):
        return datetime.fromisoformat(value).astimezone(KYIV) if value else None

    return Trip(
        raw["instance_id"],
        raw["source_trip_id"],
        raw["number"],
        date.fromisoformat(raw["service_date"]),
        tuple(
            StopTime(
                row["station_id"],
                row["sequence"],
                timestamp(row["arrival"]),
                timestamp(row["departure"]),
                row["pickup"],
                row["dropoff"],
                station_name=row.get("station_name"),
            )
            for row in raw["stops"]
        ),
        date.fromisoformat(raw["valid_from"]) if raw.get("valid_from") else None,
        date.fromisoformat(raw["valid_until"]) if raw.get("valid_until") else None,
        raw.get("operating_days"),
    )


class ProfileCoordinator(DataUpdateCoordinator[dict[date, str]]):
    """One coordinator per profile, sharing a single HTTP client."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry, client: TimetableClient):
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=DOMAIN,
            update_interval=timedelta(minutes=entry.data.get("interval_minutes", DEFAULT_INTERVAL)),
        )
        self._set_profile(entry)
        self.entry = entry
        self.client = client
        self.operations = None
        self.horizon = entry.data.get("horizon", DEFAULT_HORIZON)
        self.base_interval = self.update_interval
        self.checked = {}
        self.deferred = {}
        self.next_refresh = None
        self.categories = set(entry.data.get("categories", EVENT_TYPES))
        self.store = Store(hass, 1, f"{DOMAIN}.{entry.entry_id}", atomic_writes=True)
        self.cached: dict[date, tuple[Trip, ...]] = {}
        self.partial: dict[date, tuple[Trip, ...]] = {}
        self.last_sync: datetime | None = None
        self.issues: set[str] = set()
        self.anchor_status: dict[date, str] = {}
        self.disputed: set[str] = set()
        self.removal_progress: dict[str, dict] = {}
        self.removal_trips: dict[str, tuple[Trip, ...]] = {}
        self.listed_missing: dict[str, set[str]] = {}
        self.far_attempts: dict[str, float] = {}
        self.scan_pending: set[date] = set()
        self._commit_task: asyncio.Task | None = None
        self._suspended = False
        self.journal: Journal
        self.data = {}

    def _set_profile(self, entry):
        self._settings = dict(entry.data)
        self.profile = Profile(
            entry.entry_id,
            entry.title,
            expand_stations(entry.data["origins"]),
            expand_stations(entry.data["destinations"]),
            entry.data.get("walk_minutes", 0),
            entry.data.get("buffer_minutes", 0),
            entry.data.get("reverse", True),
            entry.data.get("station_walk_minutes", {}),
            entry.data.get("board_primary", "reachable_first"),
        )

    def update_local_settings(self, entry):
        local = {
            "walk_minutes",
            "station_walk_minutes",
            "buffer_minutes",
            "board_primary",
            "station_names",
        }
        defaults = {
            "reverse": True,
            "categories": list(EVENT_TYPES),
            "horizon": DEFAULT_HORIZON,
            "interval_minutes": DEFAULT_INTERVAL,
            "operational_monitoring": False,
            "name": self.profile.name,
        }
        changed = {
            k
            for k in self._settings.keys() | entry.data.keys()
            if self._settings.get(k, defaults.get(k)) != entry.data.get(k, defaults.get(k))
        }
        if entry.title != self.profile.name or not changed <= local:
            return False
        self._set_profile(entry)
        self.async_update_listeners()
        return True

    @property
    def signal(self) -> str:
        return f"{DOMAIN}_{self.profile.profile_id}_change"

    @property
    def scope(self) -> list:
        return [
            sorted(self.profile.origins),
            sorted(self.profile.destinations),
            self.entry.data.get("from_time"),
            self.entry.data.get("to_time"),
        ]

    @property
    def directions(self) -> tuple[str, ...]:
        return ("forward", "reverse") if self.profile.reverse else ("forward",)

    async def restore(self) -> None:
        if isinstance(self.client, TimetableClient):
            self.client.by_profile[self.profile.profile_id] += 0
            runtime = self.hass.data.setdefault(DOMAIN, {})
            await self.client.restore_budget()
            if "editions" not in runtime:
                runtime["editions"] = Store(self.hass, 1, f"{DOMAIN}.editions", atomic_writes=True)
            self.editions = runtime["editions"]
            await self.client.checkpoint(self.editions, restore=True)
        stored = await self.store.async_load() or {}
        journal_state = stored.get("journal")
        if stored.get("scope") == self.scope:
            try:
                self.cached = {
                    date.fromisoformat(key): tuple(map(_load_trip, trips))
                    for key, trips in stored.get("days", {}).items()
                }
                self.partial = {
                    date.fromisoformat(key): tuple(map(_load_trip, trips))
                    for key, trips in stored.get("partial_days", {}).items()
                }
                if last_sync := stored.get("last_sync"):
                    self.last_sync = datetime.fromisoformat(last_sync)
                self.disputed = set(stored.get("disputed", ()))
                self.removal_progress = stored.get("removal_progress", {})
                self.removal_trips = {
                    key: tuple(map(_load_trip, trips))
                    for key, trips in stored.get("removal_trips", {}).items()
                }
                self.listed_missing = {
                    key: set(ids) for key, ids in stored.get("listed_missing", {}).items()
                }
                self.checked = {
                    date.fromisoformat(k): float(v) for k, v in stored.get("checked", {}).items()
                }
                self.deferred = {
                    date.fromisoformat(k): tuple(v) for k, v in stored.get("deferred", {}).items()
                }
                if stored.get("verified_reverse") != self.profile.reverse:
                    self.checked.clear()
                    self.deferred.clear()
                self.far_attempts = stored.get("far_attempts", {})
                self.scan_pending = {
                    date.fromisoformat(day) for day in stored.get("scan_pending", ())
                }
                if isinstance(self.client, TimetableClient):
                    self.client.restore_scans(self.profile, stored.get("candidate_scans", []))
            except ValueError, TypeError, KeyError:
                _LOGGER.warning("Stored timetable cache is invalid")
                self.cached = {}
                self.partial = {}
        elif journal_state:
            journal_state = {
                **journal_state,
                "snapshots": {},
                "pending": {},
                "corroborated_pending": {},
            }
        self.journal = Journal(self.profile.profile_id, _stage_only, state=journal_state)
        self.anchor_status = dict.fromkeys(self.partial, "partial") | dict.fromkeys(
            self.cached, "stale"
        )
        self.data = {day: self._daily_status(day) for day in self.anchor_status}

    @staticmethod
    def _proof_key(day: date, direction: str) -> str:
        return f"{day.isoformat()}:{direction}"

    async def _commit(self, payload: dict) -> None:
        if self._suspended:
            raise UpdateFailed("profile is unloading")
        task = self.hass.async_create_task(self._write_and_verify(payload))
        self._commit_task = task
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            # Cancelling the awaiting refresh cannot stop an atomic rename in the executor.
            await asyncio.gather(task, return_exceptions=True)
            raise
        finally:
            self._commit_task = None

    async def async_pause_updates(self) -> None:
        """Prevent new writes and drain any commit before unload or deletion."""
        self._suspended = True
        if task := self._commit_task:
            await asyncio.gather(asyncio.shield(task), return_exceptions=True)

    def resume_updates(self) -> None:
        self._suspended = False

    async def _write_and_verify(self, payload: dict) -> None:
        # HA Store can log a physical write error without raising. Read the
        # on-disk envelope rather than Store's cached/pending representation.
        revision = uuid4().hex
        await self.store.async_save({**payload, "revision": revision})
        stored = await self.hass.async_add_executor_job(load_json, self.store.path)
        if not isinstance(stored, dict) or stored.get("data", {}).get("revision") != revision:
            raise UpdateFailed("timetable storage did not acknowledge the update")

    def _anchor_days(self, day: date, direction: str) -> tuple[date, ...]:
        anchor_is_origin = len(self.profile.origins) <= len(self.profile.destinations)
        if anchor_is_origin == (direction == "forward"):
            return (day,)
        return (day, day + timedelta(days=1))

    def direction_status(self, day: date, direction: str) -> str:
        status = self._direction_status(day, direction, self.anchor_status)
        if status in ("fresh", "stale") and self._proof_key(day, direction) in self.disputed:
            return "partial"
        return status

    def _direction_status(self, day: date, direction: str, anchor_status: dict[date, str]) -> str:
        statuses = [
            anchor_status.get(key, "unavailable") for key in self._anchor_days(day, direction)
        ]
        if all(value == "fresh" for value in statuses):
            return "fresh"
        if all(value in ("fresh", "stale") for value in statuses):
            return "stale"
        return "unavailable" if all(value == "unavailable" for value in statuses) else "partial"

    def _daily_status(self, day: date) -> str:
        return max(
            (self.direction_status(day, direction) for direction in self.directions),
            key=("fresh", "stale", "partial", "unavailable").index,
        )

    def journeys(
        self, day: date, direction: str, *, snapshot=None, operational=False, as_of=None, **filters
    ):
        # Boarding on the non-anchor side may precede an anchor stop after midnight.
        primary = self.cached if snapshot is None else snapshot
        trips = {}
        for candidate_day in self._anchor_days(day, direction):
            candidate_trips = primary.get(candidate_day)
            if candidate_trips is None and snapshot is None:
                candidate_trips = self.partial.get(candidate_day)
            for trip in candidate_trips or ():
                trips.setdefault(trip.instance_id, trip)
        if snapshot is None:
            key = self._proof_key(day, direction)
            listed = self.listed_missing.get(key, set())
            for trip in self.removal_trips.get(key, ()):
                if trip.source_trip_id in listed:
                    trips.setdefault(trip.instance_id, trip)
        if self.entry.data.get("from_time") and "from_time" not in filters:
            filters["from_time"] = time.fromisoformat(self.entry.data["from_time"])
        if self.entry.data.get("to_time") and "to_time" not in filters:
            filters["to_time"] = time.fromisoformat(self.entry.data["to_time"])
        if operational and self.operations is not None:
            now = as_of or filters.get("ready_at") or datetime.now(UTC)
            filters["excluded"] = filters.get(
                "excluded", frozenset()
            ) | self.operations.cancellations(trips.values(), now)
            filters["expected_arrivals"] = self.operations.expected_arrivals(trips.values(), now)
        return plan(trips.values(), self.profile, day=day, direction=direction, **filters)

    def _records(self, day: date, direction: str, snapshot, baseline: dict) -> dict:
        groups = self.journeys(day, direction, snapshot=snapshot, from_time=None, to_time=None)
        visible = {
            item.trip.instance_id: item.journeys
            for item in self.journeys(day, direction, snapshot=snapshot)
        }
        keys = _record_keys([item.trip for item in groups], baseline)
        records = {}
        for key, item in zip(keys, groups, strict=True):
            records[key] = {
                "number": item.trip.number,
                "instance_id": item.trip.instance_id,
                "source_trip_id": item.trip.source_trip_id,
                "calendar": {
                    "days": item.trip.operating_days,
                    "valid_from": item.trip.valid_from.isoformat()
                    if item.trip.valid_from
                    else None,
                    "valid_until": item.trip.valid_until.isoformat()
                    if item.trip.valid_until
                    else None,
                },
                "departure": item.recommended.boarding.departure.isoformat(),
                "arrival": item.recommended.arrival.arrival.isoformat(),
                "stops": [stop.station_id for stop in item.trip.stops],
                "options": [
                    {
                        "board": leg.boarding.station_id,
                        "alight": leg.arrival.station_id,
                        "board_sequence": leg.boarding.sequence,
                        "arrival_sequence": leg.arrival.sequence,
                        "departure": leg.boarding.departure.isoformat(),
                        "arrival": leg.arrival.arrival.isoformat(),
                    }
                    for leg in item.journeys
                ],
                "visible_options": [
                    {"departure": leg.boarding.departure.isoformat()}
                    for leg in visible.get(item.trip.instance_id, ())
                ],
                "window_configured": bool(
                    self.entry.data.get("from_time") or self.entry.data.get("to_time")
                ),
            }
        return records

    def next_journeys(self, now: datetime, direction: str, **filters):
        limit = self.horizon
        if deadline := filters.get("arrive_by_datetime"):
            limit = min(limit, (deadline.astimezone(KYIV).date() - now.date()).days + 1)
        combined = []
        sort = filters.get("sort", "departure")
        across = filters.pop("search_scope", "first_day") == "horizon"
        scheduled = filters.pop("scheduled", False)
        for offset in range(limit):
            day = now.date() + timedelta(days=offset)
            if scheduled:
                groups = self.journeys(day, direction, depart_after=now, **filters)
            else:
                groups = self.journeys(day, direction, ready_at=now, operational=True, **filters)
            if groups:
                if not across:
                    return day, groups
                combined.extend(groups)
        if combined:
            ranked = merge_groups(combined, self.profile, direction, sort)
            return ranked[0].recommended.boarding.departure.date(), ranked
        return now.date(), ()

    def search_status(self, start: date, stop: date, direction: str) -> str:
        statuses = {
            self.direction_status(start + timedelta(days=offset), direction)
            for offset in range((stop - start).days + 1)
        }
        if statuses == {"unavailable"}:
            return "unavailable"
        if statuses & {"unavailable", "partial"}:
            return "partial"
        return "stale" if "stale" in statuses else "fresh"

    async def _async_update_data(self) -> dict[date, str]:
        now = datetime.now(KYIV)
        today = now.date()
        days = [today + timedelta(days=offset) for offset in range(self.horizon)]
        anchor_days = sorted(
            {
                anchor
                for day in days
                for direction in self.directions
                for anchor in self._anchor_days(day, direction)
            }
        )
        keys = {self._proof_key(day, direction) for day in days for direction in self.directions}
        progress = {
            key: deepcopy(self.removal_progress[key]) for key in keys & self.removal_progress.keys()
        }
        retained = {key: self.removal_trips[key] for key in keys & self.removal_trips.keys()}
        listed = {key: set(self.listed_missing[key]) for key in keys & self.listed_missing.keys()}
        disputed = self.disputed & keys
        staged = Journal(self.profile.profile_id, _stage_only, state=self.journal.to_dict())
        previous = staged.to_dict()["snapshots"]
        anchor_status = {}
        issues = set()
        partial = {day: trips for day, trips in self.partial.items() if day in anchor_days}
        cache = {day: trips for day, trips in self.cached.items() if day in anchor_days}
        attempts = {
            day.isoformat(): self.far_attempts[day.isoformat()]
            for day in anchor_days
            if day.isoformat() in self.far_attempts
        }
        scan_pending = self.scan_pending & set(anchor_days)
        near = {
            anchor
            for day in days[:_NEAR_DAYS]
            for direction in self.directions
            for anchor in self._anchor_days(day, direction)
        }
        checked = {k: v for k, v in self.checked.items() if k in anchor_days}
        deferred = {k: v for k, v in self.deferred.items() if k in anchor_days}
        adaptive = isinstance(self.client, TimetableClient)
        if adaptive:
            self.client.expire_before(today)
        base = self.base_interval.total_seconds()

        def lifetime(day):
            if day in near:
                return base
            return max(base, 43200 if (day - today).days < 7 else 86400)

        def due(day):
            age = now.timestamp() - checked.get(day, 0)
            return (
                not adaptive or day in deferred or day not in cache or not 0 <= age < lifetime(day)
            )

        def order(day):
            # Aging prevents a broken board from monopolizing the next round.
            return (attempts.get(day.isoformat(), 0), day)

        near_queue = sorted((day for day in near if due(day)), key=order if adaptive else None)
        far = sorted((day for day in anchor_days if day not in near and due(day)), key=order)
        distant = far[:_FAR_BATCH]
        if adaptive and far:
            pending = next(
                (
                    d
                    for d in far
                    if d in scan_pending and "station_board_unverified" not in deferred.get(d, ())
                ),
                None,
            )
            if pending is not None:
                # Alternate first access with cold dates when only one can fit.
                if int(now.timestamp() // 3600) % 2:
                    distant = [pending, *[d for d in far if d != pending][: _FAR_BATCH - 1]]
                elif pending not in distant:
                    distant[-1] = pending
        refreshing = set(near_queue + distant)
        for day in anchor_days:
            if day not in refreshing:
                anchor_status[day] = (
                    ("stale" if due(day) else "fresh")
                    if day in cache
                    else "partial"
                    if day in partial
                    else "unavailable"
                )
                issues.update(deferred.get(day, ()))
        touched = set()

        async def read_anchor(day: date) -> None:
            result = await self.client.schedule(self.profile, day)
            touched.add(day)
            if (
                "request_budget_exceeded" not in result.issues
                or "station_board_unverified" not in result.issues
            ):
                attempts[day.isoformat()] = now.timestamp()
            if result.complete:
                checked[day] = now.timestamp()
                deferred.pop(day, None)
            else:
                deferred[day] = result.issues
            if "candidate_scan_pending" in result.issues:
                scan_pending.add(day)
            elif result.complete:
                scan_pending.discard(day)
            if result.complete:
                cache[day] = result.trips
                partial.pop(day, None)
                anchor_status[day] = "fresh"
            else:
                issues.update(result.issues)
                if day in cache:
                    partial.pop(day, None)
                    anchor_status[day] = "stale"
                elif result.trips:
                    partial[day] = result.trips
                    anchor_status[day] = "partial"
                elif day in partial:
                    anchor_status[day] = "partial"
                else:
                    anchor_status[day] = "unavailable"

        profiles = [
            entry.entry_id
            for entry in self.hass.config_entries.async_entries(DOMAIN)
            if entry.disabled_by is None
        ]

        def share(phase, limit):
            if adaptive:
                participants = profiles
                if phase == "far":
                    participants = [
                        entry.entry_id
                        for entry in self.hass.config_entries.async_entries(DOMAIN)
                        if entry.disabled_by is None
                        and entry.data.get("horizon", DEFAULT_HORIZON) > _NEAR_DAYS
                    ]
                allowance = self.client.allowance(
                    phase,
                    self.profile.profile_id,
                    participants,
                    min(len(self.profile.origins), len(self.profile.destinations)),
                )
                if phase == "far" and allowance.board_hours > 12 and distant:
                    # Continue the oldest wide board before its first page expires.
                    distant.sort(
                        key=lambda d: ("station_board_unverified" not in deferred.get(d, ()), d)
                    )
                return allowance
            return RequestAllowance(limit, phase)

        near_budget = share("near", 64)
        midnight_reserve = (
            _midnight_reserve(now, self.profile, len(near_queue), near_budget.remaining)
            if adaptive and today in cache
            else 0
        )
        for index, day in enumerate(near_queue):
            reserve = (
                self.client.near_board_reserve(
                    self.profile, near_queue[index:], near_budget.remaining - midnight_reserve
                )
                if adaptive
                else 0
            )
            with request_budget(near_budget, reserve=reserve + midnight_reserve):
                await read_anchor(day)
        # Stagger large, previously verified boards across two rolling quotas.
        # Warming does not advance checked, change coverage or publish new trips.
        prepare_in = []
        if adaptive and base >= 6 * 3600:
            # Leave one board round and at least one detail for imminent work.
            reserve = min(
                near_budget.remaining,
                len(near) * min(len(self.profile.origins), len(self.profile.destinations)) + 1,
            )
            for day in sorted(near):
                if (
                    day not in checked
                    or day in deferred
                    or not self.client.can_prepare_details(self.profile, day)
                ):
                    continue
                until_due = checked[day] + base - now.timestamp()
                if until_due > 3600:
                    prepare_in.append(until_due - 3600)
                elif 53 * 60 < until_due and not deferred and near_budget.remaining > reserve:
                    with request_budget(near_budget, reserve=reserve):
                        await self.client.prepare_details(self.profile, day)
                    # A cold scan's first batch can still be cached at the first wake-up.
                    if until_due > 58 * 60 and near_budget.remaining > reserve:
                        prepare_in.append(until_due - 58 * 60)

        with request_budget(share("far", 10)):
            for day in distant:
                await read_anchor(day)
        proof_budget = share("proof", 16)
        published = []
        scopes = sorted(
            ((day, direction) for day in days for direction in self.directions),
            key=lambda scope: (
                progress.get(self._proof_key(*scope), {}).get("last_attempt", 0),
                *scope,
            ),
        )
        for day, direction in scopes:
            key = self._proof_key(day, direction)
            complete = self._direction_status(day, direction, anchor_status) == "fresh"
            if not touched.intersection(self._anchor_days(day, direction)) and key not in disputed:
                continue
            baseline = previous.get(direction, {}).get(day.isoformat(), {})
            records = self._records(day, direction, cache, baseline) if complete else {}
            missing = set(baseline) - set(records) if complete else set()
            confirmed = set()
            unfinished = False
            if missing:
                disputed.add(key)
                ids = {
                    record_id: baseline[record_id].get("source_trip_id") for record_id in missing
                }
                valid_ids = {source_id for source_id in ids.values() if source_id}
                if valid_ids:
                    before = {
                        trip.instance_id: trip
                        for anchor in self._anchor_days(day, direction)
                        for trip in self.cached.get(anchor, ())
                        if trip.source_trip_id in valid_ids
                    }
                    for trip in retained.get(key, ()):
                        if trip.source_trip_id in valid_ids:
                            before.setdefault(trip.instance_id, trip)
                    retained[key] = tuple(before.values())
                    proof_state = progress.setdefault(key, {})
                    allowance_before = proof_budget.remaining
                    size_before = len(proof_state.get("pairs", {}))
                    with request_budget(proof_budget):
                        absent = await self.client.corroborate_removals(
                            self.profile,
                            day,
                            direction,
                            valid_ids,
                            proof_state,
                            interval_seconds=self.base_interval.total_seconds(),
                        )
                    if (
                        proof_budget.remaining != allowance_before
                        or len(proof_state.get("pairs", {})) != size_before
                        or absent is not None
                    ):
                        proof_state["last_attempt"] = now.timestamp()
                    unfinished = absent is None
                    if not unfinished:
                        listed[key] = valid_ids - absent
                    else:
                        positive = listed.setdefault(key, set())
                        positive.intersection_update(valid_ids)
                        for proof in progress[key].get("pairs", {}).values():
                            positive.update(valid_ids.intersection(proof["present"]))
                    confirmed = {
                        record_id
                        for record_id, source_id in ids.items()
                        if source_id in (absent or ())
                    }
            elif complete:
                disputed.discard(key)
                progress.pop(key, None)
                retained.pop(key, None)
                listed.pop(key, None)
            events = await staged.observe(
                direction,
                day,
                records,
                complete=complete,
                active_days=days,
                source_url=SOURCE_URL,
                confirmed_missing=confirmed,
                preserve_missing=unfinished,
            )
            removed_ids = sum(event["event_type"] == "removed" for event in events)
            if missing and removed_ids == len(missing):
                disputed.discard(key)
                progress.pop(key, None)
                retained.pop(key, None)
                listed.pop(key, None)
            published.extend(event for event in events if event["event_type"] in self.categories)
        if disputed:
            issues.add("removal_unverified")
        near_days = days[:_NEAR_DAYS]
        last_sync = self.last_sync
        if near.intersection(touched) and all(
            self._direction_status(day, direction, anchor_status) == "fresh"
            and self._proof_key(day, direction) not in disputed
            for day in near_days
            for direction in self.directions
        ):
            last_sync = datetime.fromtimestamp(min(checked[d] for d in near), UTC)
        if adaptive:
            await self.client.checkpoint(self.editions)
        await self._commit(
            {
                "scope": self.scope,
                "days": {
                    day.isoformat(): list(map(_dump_trip, trips)) for day, trips in cache.items()
                },
                "partial_days": {
                    day.isoformat(): list(map(_dump_trip, trips)) for day, trips in partial.items()
                },
                "last_sync": last_sync.isoformat() if last_sync else None,
                "journal": staged.to_dict(),
                "removal_progress": progress,
                "removal_trips": {
                    key: list(map(_dump_trip, trips)) for key, trips in retained.items()
                },
                "listed_missing": {key: sorted(ids) for key, ids in listed.items()},
                "disputed": sorted(disputed),
                "far_attempts": attempts,
                "verified_reverse": self.profile.reverse,
                "checked": {k.isoformat(): v for k, v in checked.items()},
                "deferred": {k.isoformat(): v for k, v in deferred.items()},
                "scan_pending": sorted(day.isoformat() for day in scan_pending),
                "candidate_scans": self.client.export_scans(self.profile, anchor_days)
                if isinstance(self.client, TimetableClient)
                else [],
            }
        )
        if self._suspended:
            return self.data
        self.cached, self.partial = cache, partial
        self.anchor_status, self.issues = anchor_status, issues
        self.journal, self.last_sync = staged, last_sync
        self.disputed, self.removal_progress, self.far_attempts = disputed, progress, attempts
        self.removal_trips, self.listed_missing = retained, listed
        self.scan_pending = scan_pending
        self.checked, self.deferred = checked, deferred
        if adaptive:
            midnight = datetime.combine(today + timedelta(days=1), time.min, KYIV)
            delay = min(base, max(60, midnight.timestamp() - now.timestamp() + 5))
            if prepare_in:
                delay = min(delay, max(60, min(prepare_in)))
            if disputed or len(far) > len(distant) or deferred:
                delay = min(delay, 3600)
            if any("request_budget_exceeded" in deferred.get(d, ()) for d in near):
                delay = min(delay, self.client.near_retry_delay(self.profile.profile_id))
            for day in checked:
                remaining = checked[day] + lifetime(day) - now.timestamp()
                if remaining > 0:
                    delay = min(delay, max(60, remaining))
            self.update_interval = timedelta(seconds=delay)
            self.next_refresh = datetime.now(UTC) + self.update_interval
        coverage = {day: self._daily_status(day) for day in days}
        self.data = coverage
        for event in published:
            async_dispatcher_send(self.hass, self.signal, event)
        return coverage
