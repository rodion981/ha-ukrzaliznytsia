"""Per-profile operational state and durable transitions."""

from __future__ import annotations

import logging
from dataclasses import asdict, replace
from datetime import UTC, date, datetime, timedelta
from typing import TYPE_CHECKING
from uuid import uuid4

from homeassistant.core import callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.storage import Store
from homeassistant.util.file import WriteError
from homeassistant.util.json import load_json

from .client import TimetableClient
from .const import DOMAIN
from .operational_feed import OperationalFeed
from .operations import (
    FORECAST_TTL,
    OperationalObservation,
    OperationalStatus,
    cancellation_matches,
    match_observations,
)
from .planner import plan
from .source_parser import KYIV

if TYPE_CHECKING:
    from .coordinator import ProfileCoordinator

_LOGGER = logging.getLogger(__name__)
_DATETIME_FIELDS = (
    "published_at",
    "received_at",
    "expires_at",
    "planned_arrival",
    "expected_arrival",
    "actual_arrival",
)
OPERATIONAL_EVENT_TYPES = ("train_delayed", "train_delay_changed", "train_cancelled")


def _dump(item: OperationalObservation) -> dict:
    raw = asdict(item)
    raw["service_date"] = item.service_date.isoformat()
    for key in _DATETIME_FIELDS:
        if raw[key] is not None:
            raw[key] = raw[key].isoformat()
    return raw


def _load(raw: dict) -> OperationalObservation:
    values = dict(raw)
    values["service_date"] = date.fromisoformat(values["service_date"])
    values["status"] = OperationalStatus(values["status"])
    values["route"] = tuple(values["route"])
    for key in _DATETIME_FIELDS:
        if values[key] is not None:
            point = datetime.fromisoformat(values[key])
            if point.utcoffset() is None:
                raise ValueError("missing operational timestamp offset")
            values[key] = point
    return OperationalObservation(**values)


class OperationalProfile:
    """Project one shared feed into a profile, with no writes to schedule storage."""

    def __init__(self, coordinator: ProfileCoordinator, feed: OperationalFeed):
        self.coordinator = coordinator
        self.feed = feed
        self.store = Store(
            coordinator.hass,
            1,
            f"{DOMAIN}.{coordinator.profile.profile_id}.operations",
            atomic_writes=True,
        )
        self.items: dict[tuple[str, int | None], OperationalObservation] = {}
        self.journal: list[dict] = []
        self.ambiguous = self.unmatched = 0
        self._match_result = None
        self._matched_at = None
        self._matched_feed_at = None
        self._baseline = False
        self._processed = None
        self._historical = {}
        self._partial_only = frozenset()
        self._active = False
        self._writable = True
        self._task = None
        self._unsubscribes = []

    @property
    def signal(self) -> str:
        return f"{self.coordinator.signal}_operational"

    async def restore(self) -> None:
        try:
            value = await self.store.async_load() or {}
        except HomeAssistantError, OSError:
            self._writable = False
            _LOGGER.warning("Operational storage is unavailable; planned schedules remain enabled")
            return
        try:
            if not isinstance(value, dict):
                raise ValueError("invalid operational state")
            self.journal = list(value.get("journal", []))[-100:]
            if value.get("scope") == self.coordinator.scope:
                self.items = {
                    item.key: item for raw in value.get("items", []) if (item := _load(raw))
                }
                self._baseline = value.get("baseline") is True
                if value.get("matched_feed_at"):
                    stamp = datetime.fromisoformat(value["matched_feed_at"])
                    if stamp.utcoffset() is not None:
                        self._matched_feed_at = stamp
        except KeyError, TypeError, ValueError:
            self.items.clear()
            self._baseline = False
            _LOGGER.warning("Invalid cached operational observations were discarded")

    @callback
    def start(self) -> None:
        self._active = True
        self._unsubscribes = [
            self.coordinator.async_add_listener(self._changed),
            self.feed.async_add_listener(self._changed),
        ]
        self._changed()

    async def stop(self) -> None:
        self._active = False
        for unsubscribe in self._unsubscribes:
            unsubscribe()
        self._unsubscribes.clear()
        if self._task is not None:
            await self._task

    @callback
    def _changed(self) -> None:
        if self._active and (self._task is None or self._task.done()):
            self._task = self.coordinator.hass.async_create_task(self._update())

    def _same_input(self, snapshot, cache, partial) -> bool:
        previous = self._processed
        return bool(
            previous
            and previous[0] is snapshot
            and previous[1] is cache
            and previous[2] is partial
            and previous[3] == self.feed.last_update_success
        )

    async def _update(self) -> None:
        while self._active:
            snapshot = self.feed.data
            cache = self.coordinator.cached
            partial = self.coordinator.partial
            if self._same_input(snapshot, cache, partial):
                return
            successful = self.feed.last_update_success
            now = datetime.now(UTC)
            yesterday = now.astimezone(KYIV).date() - timedelta(days=1)
            self._historical = {
                key: trip
                for key, trip in self._historical.items()
                if trip.service_date == yesterday
            }
            full_ids = {trip.instance_id for trips in cache.values() for trip in trips}
            # Keep dated candidates visible even while the wider date is incomplete.
            previews = {
                trip.instance_id: trip
                for day, trips in partial.items()
                if day not in cache
                for trip in trips
            }
            self._partial_only = (
                frozenset((self._partial_only & self._historical.keys()) | previews.keys())
                - full_ids
            )
            self._historical.update(previews)
            self._historical.update(
                (trip.instance_id, trip) for trips in cache.values() for trip in trips
            )
            if snapshot is not None and (cache or partial) and not await self._merge(snapshot, now):
                return
            self._processed = (snapshot, cache, partial, successful)
            if self._active:
                self.coordinator.async_update_listeners()

    async def _merge(self, snapshot, now: datetime) -> bool:
        if not self._writable:
            return True
        result = match_observations(
            snapshot, self._historical.values(), now, partial_only=self._partial_only
        )
        self._match_result, self._matched_at = result, now
        self.ambiguous, self.unmatched = result.ambiguous, result.unmatched
        items = {
            key: item
            for key, item in self.items.items()
            if now - item.expires_at < timedelta(days=2)
        }
        events = []
        newer_feed = self._matched_feed_at is None or snapshot.received_at > self._matched_feed_at
        for key, item in items.copy().items():
            contradicts_cancel = (
                item.status == OperationalStatus.CANCELLED
                and item.instance_id in result.active_instances
            )
            if (
                (
                    item.instance_id in result.conflicted_instances
                    or key in result.conflicted_keys
                    or contradicts_cancel
                )
                and item.expires_at > now
                and snapshot.published_at >= item.published_at
            ):
                items[key] = replace(item, expires_at=now)
        for item in result.observations:
            if item.expires_at <= now:
                continue
            before = items.get(item.key)
            if before and before.published_at > item.published_at:
                continue
            items[item.key] = item
            if not self._baseline or not newer_feed:
                continue
            if before is None:
                kind = (
                    "train_cancelled"
                    if item.status == OperationalStatus.CANCELLED
                    else "train_delayed"
                )
            elif before.delay_minutes != item.delay_minutes:
                kind = "train_delay_changed"
            else:
                continue
            for direction in self._directions(item):
                events.append(self._event(kind, item, before, direction, now))
        if self._baseline and items == self.items and not newer_feed:
            return True
        cursor = self.journal[-1].get("cursor", 0) if self.journal else 0
        for offset, event in enumerate(events, start=1):
            event["cursor"] = cursor + offset
        journal = (self.journal + events)[-100:]
        revision = uuid4().hex
        try:
            await self.store.async_save(
                {
                    "scope": self.coordinator.scope,
                    "baseline": True,
                    "matched_feed_at": max(
                        self._matched_feed_at or snapshot.received_at, snapshot.received_at
                    ).isoformat(),
                    "items": list(map(_dump, items.values())),
                    "journal": journal,
                    "revision": revision,
                }
            )
            envelope = await self.coordinator.hass.async_add_executor_job(
                load_json, self.store.path
            )
            if (
                not isinstance(envelope, dict)
                or envelope.get("data", {}).get("revision") != revision
            ):
                raise WriteError("operational storage did not acknowledge the update")
        except HomeAssistantError, OSError, WriteError:
            _LOGGER.warning("Could not persist operational observations")
            return False
        self.items, self.journal, self._baseline = items, journal, True
        if newer_feed:
            self._matched_feed_at = snapshot.received_at
        if self._active:
            for event in events:
                async_dispatcher_send(self.coordinator.hass, self.signal, event)
        return True

    def _directions(self, item: OperationalObservation) -> tuple[str, ...]:
        trip = self._historical[item.instance_id]
        days = {stop.departure.date() for stop in trip.stops if stop.departure}
        return tuple(
            direction
            for direction in self.coordinator.directions
            if any(
                item.sequence is None or journey.arrival.sequence == item.sequence
                for day in days
                for group in plan((trip,), self.coordinator.profile, day=day, direction=direction)
                for journey in group.journeys
            )
        )

    def _event(self, kind, item, before, direction, now) -> dict:
        return {
            "event_type": kind,
            "change_id": uuid4().hex,
            "profile_id": self.coordinator.profile.profile_id,
            "instance_id": item.instance_id,
            "number": item.number,
            "direction": direction,
            "station_id": item.station_id,
            "previous_status": before.status if before else OperationalStatus.UNKNOWN,
            "operational_status": item.status,
            "previous_delay_minutes": before.delay_minutes if before else None,
            "delay_minutes": item.delay_minutes,
            "planned_arrival": item.planned_arrival.isoformat() if item.planned_arrival else None,
            "expected_arrival": item.expected_arrival.isoformat()
            if item.expected_arrival
            else None,
            "source_url": item.source_url,
            "published_at": item.published_at.isoformat(),
            "received_at": item.received_at.isoformat(),
            "detected_at": now.isoformat(),
        }

    def observations_for(self, trip, stop, now) -> OperationalObservation | None:
        cancelled = self.items.get((trip.instance_id, None))
        if cancelled is not None and not cancellation_matches(cancelled, trip):
            cancelled = None
        if cancelled is not None and now < cancelled.expires_at:
            return cancelled
        if stop is None:
            return cancelled
        at_stop = self.items.get((trip.instance_id, stop.sequence))
        if (
            at_stop is not None
            and at_stop.station_id == stop.station_id
            and at_stop.number == trip.number
            and at_stop.planned_arrival is not None
            and stop.arrival is not None
            and at_stop.planned_arrival.astimezone(UTC) == stop.arrival.astimezone(UTC)
        ):
            return at_stop
        return cancelled

    def cancellations(self, trips, now: datetime) -> frozenset[str]:
        return frozenset(
            trip.instance_id
            for trip in trips
            if (item := self.observations_for(trip, None, now))
            and item.status == OperationalStatus.CANCELLED
            and now < item.expires_at
        )

    def expected_arrivals(self, trips, now: datetime) -> dict:
        return {
            (trip.instance_id, stop.sequence): item.expected_arrival
            for trip in trips
            for stop in trip.stops
            if (item := self.observations_for(trip, stop, now))
            and item.expected_arrival is not None
            and now < item.expires_at
        }

    def feed_status(self, now: datetime) -> str:
        if not self._writable:
            return "unavailable"
        data = self.feed.data
        if self.feed.last_update_success and data and now - data.published_at <= FORECAST_TTL:
            return "fresh"
        return "stale" if data or self.items else "unavailable"

    def diagnostics(
        self, now: datetime, number: str | None = None, *, include_rejections=False
    ) -> dict:
        snapshot = self.feed.data
        result = self._match_result
        counts = dict.fromkeys(
            (
                "received_observations",
                "relevant_observations",
                "irrelevant_observations",
                "rejected_observations",
                "matched_trips",
                "matched_station_forecasts",
                "expired_forecasts",
            ),
            0,
        )
        if result:
            counts.update(result.counts)
            counts["expired_forecasts"] += sum(
                item.expected_arrival is not None and now >= item.expires_at
                for item in result.observations
            )
        if snapshot:
            counts["received_observations"] = len(snapshot.observations)
        if not self._writable:
            state = "storage_unavailable"
        elif snapshot is None:
            state = "waiting_for_source"
        elif self._matched_at is None:
            state = "schedule_not_ready"
        elif self._matched_feed_at != snapshot.received_at:
            state = "matching_pending"
        else:
            state = "matched"
        success = getattr(self.feed, "last_success", None)
        summary = {
            **counts,
            "match_state": state,
            "initial_match_complete": self._baseline,
            "source_available": self.feed.last_update_success and success is not None,
            "last_success": success.isoformat() if success else None,
            "last_match": self._matched_at.isoformat() if self._matched_at else None,
            "source_published_at": snapshot.published_at.isoformat() if snapshot else None,
            "operational_feed_status": self.feed_status(now),
            "publication_age_seconds": int((now - snapshot.published_at).total_seconds())
            if snapshot
            else None,
            "publication_age_at_fetch_seconds": int(
                (snapshot.received_at - snapshot.published_at).total_seconds()
            )
            if snapshot
            else None,
            "forecast_ttl_seconds": int(FORECAST_TTL.total_seconds()),
            "ambiguous_matches": self.ambiguous,
            "unmatched_observations": self.unmatched,
            "rejection_reasons": result.reasons if result else {},
        }
        if isinstance(self.feed, OperationalFeed):
            summary.update(self.feed.request_diagnostics())
        if include_rejections:
            if not self._writable:
                freshness = "storage_unavailable"
            elif not self.feed.last_update_success:
                freshness = "fetch_failed"
            elif not snapshot:
                freshness = "waiting_for_source"
            elif snapshot.received_at - snapshot.published_at > FORECAST_TTL:
                freshness = "already_stale_at_fetch"
            elif now - snapshot.published_at > FORECAST_TTL:
                freshness = "expired_between_polls"
            else:
                freshness = "fresh"
            summary["freshness_reason"] = freshness
            summary["forecast_expires_at"] = (
                (snapshot.published_at + FORECAST_TTL).isoformat() if snapshot else None
            )
            # Retain one example per train in the action response only. A later
            # drill-down can otherwise see a different publication.
            samples = summary["route_mismatch_samples"] = []
            if result and state == "matched":
                for num, candidates in result.candidate_rejections.items():
                    target = snapshot.published_at.astimezone(KYIV).date().isoformat()
                    for candidate in sorted(
                        candidates,
                        key=lambda c: (
                            c["service_date"] != (c["operational"]["service_date"] or target),
                            not c["terminal_time_matches"],
                            not c["ordered_stops_in_schedule"],
                        ),
                    ):
                        if candidate["reason"] == "route_mismatch":
                            samples.append({"train_number": num, **candidate})
                            break
                    if len(samples) == 12:
                        break
            summary["relevant_rejections"] = (
                [
                    {"train_number": num, "reasons": reasons}
                    for num, reasons in result.by_number.items()
                    if num in result.candidate_rejections and set(reasons) - {"no_candidate"}
                ][:12]
                if result and state == "matched"
                else []
            )
        if number is not None:
            summary["train_number"] = number
            summary["train_in_snapshot"] = bool(
                snapshot and any(row.number == number for row in snapshot.observations)
            )
            summary["train_reasons"] = (
                result.by_number.get(number, {})
                if result
                else (
                    {"schedule_not_ready": 1}
                    if state == "schedule_not_ready" and summary["train_in_snapshot"]
                    else {}
                )
            )
            summary["candidate_rejections"] = (
                result.candidate_rejections.get(number, []) if result else []
            )
            diagnostics = []
            if isinstance(client := getattr(self.coordinator, "client", None), TimetableClient):
                statuses = self.coordinator.anchor_status
                local_day = now.astimezone(KYIV).date()
                for offset in range(min(self.coordinator.horizon + 1, 4)):
                    day = local_day + timedelta(days=offset)
                    diagnostics.append(
                        {
                            "anchor_date": day.isoformat(),
                            "schedule_status": statuses.get(day, "unavailable"),
                            "scan_pending": day in self.coordinator.scan_pending,
                            **client.scan_evidence(self.coordinator.profile, day, number),
                        }
                    )
            summary["plan_scan"] = diagnostics
            profile = self.coordinator.profile
            arrivals = set(profile.destinations)
            if profile.reverse:
                arrivals.update(profile.origins)
            readings = sorted(
                (item for item in self.items.values() if item.number == number),
                key=lambda item: (
                    item.expires_at <= now,
                    item.station_id is not None and item.station_id not in arrivals,
                    -item.service_date.toordinal(),
                ),
            )
            summary["train_matches"] = [
                {
                    "instance_id": item.instance_id,
                    "station_id": item.station_id,
                    **item.attributes(now),
                }
                for item in readings[:8]
            ]
        return summary
