"""Shared, rate-limited client for publicly exposed timetable pages."""

import asyncio
import json
import random
import re
from collections import deque
from collections.abc import Callable, Coroutine, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import asdict, dataclass, field
from datetime import UTC, date, datetime
from email.utils import parsedate_to_datetime
from itertools import islice
from math import ceil
from time import monotonic
from typing import Any

from aiohttp import ClientError, ClientSession, ClientTimeout
from bs4 import BeautifulSoup

from .const import SOURCE_URL
from .model import Profile, Trip
from .source_parser import (
    BoardRow,
    TimetableError,
    Train,
    materialize,
    parse_board,
    parse_direct,
    parse_train,
)

_ALIASES = {
    "irpin": "Ірпінь",
    "irpen": "Ірпінь",
    "sviatoshyn": "Святошин",
    "svyatoshin": "Святошин",
    "київ-пасажирський": "Київ-Пас",
    "kyiv-pasazhyrskyi": "Київ-Пас",
}
_STATION_GROUPS = {"375": ("1", "2")}
_SUBURBAN = re.compile(r"6[0-9]{3}(?:/6[0-9]{3})*")
_CITY_EXPRESS = re.compile(r"[АБAB]\d{2}(?:\s*\([\d/]+\))?")
_DETAIL_BATCH = 28
_PAIR_BATCH = 6
_OBSERVATION_LIFETIME = 72 * 3600
_COMPLETE_REVALIDATE = 6 * 3600


@dataclass(frozen=True)
class Schedule:
    """An observation within the selected anchor stations and local date."""

    trips: tuple[Trip, ...]
    complete: bool
    issues: tuple[str, ...] = ()


class SourceUnavailable(TimetableError):
    """The upstream request failed or must wait for its retry window."""


class RequestBudgetExhausted(SourceUnavailable):
    """No further network work can be done in the current budget window."""


@dataclass
class RequestAllowance:
    remaining: int
    phase: str = ""


_ALLOWANCE: ContextVar[RequestAllowance | None] = ContextVar(
    "timetable_request_allowance", default=None
)


@contextmanager
def request_budget(allowance: RequestAllowance) -> Iterator[None]:
    """Reserve a share of the hourly budget for the other refresh phases."""
    token = _ALLOWANCE.set(allowance)
    try:
        yield
    finally:
        _ALLOWANCE.reset(token)


@dataclass
class CandidateScan:
    rows: dict[str, list[tuple[str, BoardRow]]]
    resolved: dict[str, tuple[tuple[Trip, ...], str | None, float]] = field(default_factory=dict)
    priority: set[str] = field(default_factory=set)
    attempted: dict[str, float] = field(default_factory=dict)
    completed_at: float | None = None


def _retry_after(value: str | None) -> float:
    if not value:
        return 0
    try:
        if value.isdecimal():
            return float(value)
        return max(
            0, (parsedate_to_datetime(value).astimezone(UTC) - datetime.now(UTC)).total_seconds()
        )
    except OverflowError, TypeError, ValueError:
        return 0


def _search_results(raw: str) -> dict[str, str]:
    result = {}
    try:
        items = json.loads(raw)
        if not isinstance(items, list):
            raise ValueError("invalid station catalog")
        for item in items:
            identifier, kind, *_ = item["id"].split("|")
            if not identifier.isascii() or not identifier.isdecimal():
                continue
            info = BeautifulSoup(item["info"], "html.parser").get_text(" ", strip=True)
            if kind == "sid":
                result[identifier] = f"{item['label']} ({info})" if info else item["label"]
            elif kind == "geo" and identifier in _STATION_GROUPS:
                result[f"geo:{identifier}"] = item["label"]
    except (AttributeError, KeyError, TypeError, ValueError) as err:
        raise TimetableError("station catalog response not recognized") from err
    return result


def expand_stations(values: list[str]) -> tuple[str, ...]:
    expanded = []
    for value in values:
        if value.startswith("geo:"):
            expanded.extend(_STATION_GROUPS[value.removeprefix("geo:")])
        else:
            expanded.append(value)
    return tuple(dict.fromkeys(expanded))


class TimetableClient:
    """Share requests and successful parsed results across all profiles."""

    def __init__(self, session: ClientSession) -> None:
        self.session = session
        self._cache: dict[tuple, tuple[float, Any]] = {}
        self._tasks: dict[tuple, asyncio.Task] = {}
        self._semaphore = asyncio.Semaphore(2)
        self._start_lock = asyncio.Lock()
        self._next_start = 0.0
        self._retry_at = 0.0
        self._failures = 0
        self._requests: deque[float] = deque()
        self._phase_requests: dict[str, deque[float]] = {"near": deque(), "far": deque()}
        self._scans: dict[tuple, CandidateScan] = {}

    def export_scans(self, profile: Profile, days: list[date]) -> list[dict]:
        """Persist bounded, dated scan progress for this profile's station scope."""
        from .coordinator import _dump_trip

        anchors = min((profile.origins, profile.destinations), key=len)
        opposite = profile.destinations if anchors is profile.origins else profile.origins
        now = monotonic()
        wall = datetime.now(UTC).timestamp()
        saved = []
        for day in days:
            key = (
                tuple(sorted(anchors)),
                tuple(sorted(opposite)),
                day,
                profile.reverse,
                anchors is profile.origins,
            )
            if not (scan := self._scans.get(key)):
                continue
            saved.append(
                {
                    "day": day.isoformat(),
                    "anchors": list(key[0]),
                    "opposite": list(key[1]),
                    "reverse": key[3],
                    "anchor_is_origin": key[4],
                    "rows": {
                        tid: [
                            {
                                "anchor": anchor,
                                **asdict(row),
                                "arrival": row.arrival.isoformat() if row.arrival else None,
                                "departure": row.departure.isoformat() if row.departure else None,
                                "valid_from": row.valid_from.isoformat(),
                                "valid_until": row.valid_until.isoformat(),
                            }
                            for anchor, row in entries
                        ]
                        for tid, entries in scan.rows.items()
                    },
                    "resolved": {
                        tid: {
                            "trips": [_dump_trip(trip) for trip in trips],
                            "issue": issue,
                            "observed_at": wall - max(0, now - observed_at),
                        }
                        for tid, (trips, issue, observed_at) in scan.resolved.items()
                        if now - observed_at < _OBSERVATION_LIFETIME
                    },
                    "priority": sorted(scan.priority),
                    "attempted": {
                        tid: wall - max(0, now - attempted)
                        for tid, attempted in scan.attempted.items()
                    },
                    "completed_at": wall - max(0, now - scan.completed_at)
                    if scan.completed_at is not None
                    else None,
                }
            )
        return saved

    def scan_evidence(self, profile: Profile, day: date, number: str) -> dict:
        """Read bounded local scan evidence without triggering any requests."""
        anchors = min((profile.origins, profile.destinations), key=len)
        opposite = profile.destinations if anchors is profile.origins else profile.origins
        key = (
            tuple(sorted(anchors)),
            tuple(sorted(opposite)),
            day,
            profile.reverse,
            anchors is profile.origins,
        )
        scan = self._scans.get(key)
        if scan is None:
            return {"state": "no_scan", "candidates": []}
        cutoff = monotonic() - _OBSERVATION_LIFETIME
        candidates = []
        for tid, entries in scan.rows.items():
            if not any(row.number == number for _, row in entries):
                continue
            if resolved := scan.resolved.get(tid):
                trips, issue, observed = resolved
                if observed < cutoff:
                    status = "detail_expired"
                else:
                    status = issue or ("materialized" if trips else "outside_profile")
            else:
                status = "attempted_unresolved" if tid in scan.attempted else "pending"
            candidates.append({"source_trip_id": tid, "state": status})
            if len(candidates) == 8:
                break
        return {
            "state": "recorded" if candidates else "not_listed_in_scan",
            "candidates": candidates,
        }

    def restore_scans(self, profile: Profile, snapshots: list[dict]) -> None:
        """Restore work only for this scope; the next board still validates all rows."""
        from datetime import time

        from .coordinator import _load_trip

        anchors = min((profile.origins, profile.destinations), key=len)
        opposite = profile.destinations if anchors is profile.origins else profile.origins
        expected = (tuple(sorted(anchors)), tuple(sorted(opposite)))
        now = monotonic()
        wall = datetime.now(UTC).timestamp()
        for raw in snapshots[:64]:
            try:
                if (tuple(raw["anchors"]), tuple(raw["opposite"])) != expected or raw[
                    "reverse"
                ] != profile.reverse:
                    continue
                is_origin = anchors is profile.origins
                if raw["anchor_is_origin"] != is_origin:
                    continue
                key = (*expected, date.fromisoformat(raw["day"]), profile.reverse, is_origin)
                if key in self._scans:
                    continue
                rows = {}
                for tid, entries in raw["rows"].items():
                    rows[tid] = []
                    for entry in entries:
                        anchor = entry["anchor"]
                        row = BoardRow(
                            entry["tid"],
                            entry["number"],
                            time.fromisoformat(entry["arrival"]) if entry["arrival"] else None,
                            time.fromisoformat(entry["departure"]) if entry["departure"] else None,
                            date.fromisoformat(entry["valid_from"]),
                            date.fromisoformat(entry["valid_until"]),
                            entry["operating_days"],
                        )
                        if anchor not in expected[0] or row.tid != tid:
                            raise ValueError("invalid saved scan row")
                        rows[tid].append((anchor, row))
                scan = CandidateScan(rows)
                for tid, value in raw["resolved"].items():
                    age = wall - float(value["observed_at"])
                    if tid in rows and 0 <= age < _OBSERVATION_LIFETIME:
                        issue = value["issue"]
                        if issue not in (None, "unknown_train_category"):
                            raise ValueError("invalid saved scan issue")
                        trips = tuple(_load_trip(item) for item in value["trips"])
                        if any(trip.source_trip_id != tid for trip in trips):
                            raise ValueError("invalid saved scan trip")
                        scan.resolved[tid] = (trips, issue, now - age)
                scan.priority = set(raw.get("priority", ())) & rows.keys()
                scan.attempted = {
                    tid: now - max(0, wall - float(at))
                    for tid, at in raw.get("attempted", {}).items()
                    if tid in rows
                }
                completed = raw.get("completed_at")
                if completed is not None:
                    scan.completed_at = now - max(0, wall - float(completed))
                self._scans[key] = scan
                if len(self._scans) > 64:
                    self._scans.pop(next(iter(self._scans)))
            except KeyError, TypeError, ValueError, OverflowError:
                continue

    def _defer(self, retry_after: float = 0) -> None:
        self._failures += 1
        delay = min(1800, 10 * 2 ** min(self._failures - 1, 8)) + random.uniform(0, 4)
        self._retry_at = max(self._retry_at, monotonic() + max(delay, retry_after))

    async def _fetch(self, params: dict[str, str]) -> str:
        async with self._semaphore:
            async with self._start_lock:
                if monotonic() < self._retry_at:
                    raise SourceUnavailable("source retry window is active")
                await asyncio.sleep(max(0, self._next_start - monotonic()))
                now = monotonic()
                if now < self._retry_at:
                    raise SourceUnavailable("source retry window is active")
                while self._requests and self._requests[0] <= now - 3600:
                    self._requests.popleft()
                if len(self._requests) >= 90:
                    raise RequestBudgetExhausted("shared hourly request budget exhausted")
                if allowance := _ALLOWANCE.get():
                    if not allowance.remaining:
                        raise RequestBudgetExhausted("refresh phase budget exhausted")
                    if allowance.phase in self._phase_requests:
                        requests = self._phase_requests[allowance.phase]
                        while requests and requests[0] <= now - 3600:
                            requests.popleft()
                        if len(requests) >= {"near": 64, "far": 10}[allowance.phase]:
                            raise RequestBudgetExhausted("shared phase budget exhausted")
                        requests.append(now)
                    allowance.remaining -= 1
                self._requests.append(now)
                self._next_start = now + 0.35
            try:
                async with self.session.get(
                    SOURCE_URL,
                    params=params,
                    timeout=ClientTimeout(total=15),
                    allow_redirects=False,
                ) as response:
                    if response.status == 429:
                        self._defer(_retry_after(response.headers.get("Retry-After")))
                    elif response.status >= 500:
                        self._defer()
                    elif response.status in (401, 403):
                        self._defer(6 * 3600)
                    if response.status != 200:
                        raise SourceUnavailable(f"source returned HTTP {response.status}")
                    chunks = bytearray()
                    async for chunk in response.content.iter_chunked(65536):
                        chunks.extend(chunk)
                        if len(chunks) > 2_000_000:
                            raise TimetableError("timetable response exceeds its size limit")
                    if monotonic() >= self._retry_at:
                        self._failures = 0
                    return chunks.decode("utf-8", errors="strict")
            except (ClientError, TimeoutError) as err:
                self._defer()
                raise SourceUnavailable("network failure while reading timetable") from err
            except UnicodeError as err:
                raise TimetableError("timetable response is not UTF-8") from err

    async def _cached(
        self, key: tuple, ttl: int, load: Callable[[], Coroutine[Any, Any, Any]]
    ) -> Any:
        if (entry := self._cache.get(key)) and entry[0] > monotonic():
            return entry[1]
        if key not in self._tasks:

            async def run():
                try:
                    result = await load()
                    self._cache[key] = (monotonic() + ttl, result)
                    if len(self._cache) > 512:
                        self._cache.pop(min(self._cache, key=lambda item: self._cache[item][0]))
                    return result
                finally:
                    self._tasks.pop(key, None)

            task = asyncio.create_task(run())
            task.add_done_callback(_retrieve_error)
            self._tasks[key] = task
        return await asyncio.shield(self._tasks[key])

    async def search(self, term: str) -> dict[str, str]:
        value = " ".join(term.split())
        value = _ALIASES.get(value.casefold(), value)
        if not 2 <= len(value) <= 80:
            return {}

        async def load():
            raw = await self._fetch({"JSON": "geoandstation", "lng": "", "term": value})
            return await asyncio.to_thread(_search_results, raw)

        return await self._cached(("search", value.casefold()), 3600, load)

    async def board(self, sid: str, day: date) -> tuple[BoardRow, ...]:
        async def load():
            html = await self._fetch({"sid": sid, "eventdate": day.isoformat()})
            return await asyncio.to_thread(parse_board, html, sid, day)

        return await self._cached(("board", sid, day), 15 * 60, load)

    async def train(self, tid: str) -> Train:
        async def load():
            html = await self._fetch({"tid": tid})
            return await asyncio.to_thread(parse_train, html, tid)

        return await self._cached(("train", tid), 60 * 60, load)

    async def direct(
        self, start: str, end: str, day: date, *, after: float = 0
    ) -> tuple[float, frozenset[str]]:
        key = ("direct", start, end, day)
        if (cached := self._cache.get(key)) and cached[1][0] <= after:
            self._cache.pop(key)

        async def load():
            html = await self._fetch({"sid1": start, "sid2": end, "eventdate": day.isoformat()})
            ids = await asyncio.to_thread(parse_direct, html, day, (start, end))
            return datetime.now(UTC).timestamp(), ids

        return await self._cached(key, 15 * 60, load)

    async def schedule(self, profile: Profile, day: date) -> Schedule:
        """Read the smaller side of the corridor and reconcile its stop times."""
        anchors = min((profile.origins, profile.destinations), key=len)
        opposite = set(profile.destinations if anchors is profile.origins else profile.origins)
        key = (
            tuple(sorted(anchors)),
            tuple(sorted(opposite)),
            day,
            profile.reverse,
            anchors is profile.origins,
        )
        previous = self._scans.get(key)
        issues = set()
        observed: dict[str, list[tuple[str, BoardRow]]] = {}
        failed_anchors = set()
        for sid in anchors:
            try:
                for row in await self.board(sid, day):
                    if not _excluded_category(row.number):
                        observed.setdefault(row.tid, []).append((sid, row))
            except TimetableError:
                issues.add("station_board_unverified")
                failed_anchors.add(sid)

        # A failed board must not erase completed work from the previous cycle.
        if previous and failed_anchors:
            for tid, entries in previous.rows.items():
                observed.setdefault(tid, []).extend(
                    entry for entry in entries if entry[0] in failed_anchors
                )
            observed = {tid: entries for tid, entries in observed.items() if entries}
        for entries in observed.values():
            entries.sort(key=lambda entry: entry[0])

        scan = previous
        due = (
            previous is not None
            and previous.completed_at is not None
            and monotonic() - previous.completed_at >= _COMPLETE_REVALIDATE
        )
        if scan is None or scan.rows != observed:
            scan = CandidateScan(observed)
            if previous and not due:
                scan.completed_at = previous.completed_at
                scan.resolved = {
                    tid: result
                    for tid, result in previous.resolved.items()
                    if observed.get(tid) == previous.rows.get(tid)
                }
                scan.attempted = {
                    tid: last
                    for tid, last in previous.attempted.items()
                    if observed.get(tid) == previous.rows.get(tid)
                }
            self._scans[key] = scan
            if len(self._scans) > 64:
                self._scans.pop(next(iter(self._scans)))
            if len(observed) > _DETAIL_BATCH:
                # Pair results guide order only: they cannot exclude late or missing entries.
                pairs = ((a, b) for a in anchors for b in sorted(opposite))
                for start, end in islice(pairs, 2):
                    for pair in ((start, end), (end, start)):
                        try:
                            _, ids = await self.direct(*pair, day)
                            scan.priority.update(ids)
                        except TimetableError:
                            continue
        elif due:
            scan.resolved.clear()
            scan.attempted.clear()
            scan.completed_at = None
        new_details = 0
        cutoff = monotonic() - _OBSERVATION_LIFETIME
        outstanding = [
            tid for tid in observed if tid not in scan.resolved or scan.resolved[tid][2] < cutoff
        ]
        for tid in sorted(
            outstanding,
            key=lambda tid: (
                tid in scan.attempted,
                scan.attempted.get(tid, 0),
                tid not in scan.priority,
                tid,
            ),
        ):
            cached = self._cache.get(("train", tid))
            needs_request = (
                not (cached and cached[0] > monotonic()) and ("train", tid) not in self._tasks
            )
            if needs_request and new_details >= _DETAIL_BATCH:
                continue
            new_details += needs_request
            scan.attempted[tid] = monotonic()
            try:
                train = await self.train(tid)
                if not _serves_profile(train, profile):
                    scan.resolved[tid] = ((), None, monotonic())
                elif not _SUBURBAN.fullmatch(train.number):
                    scan.resolved[tid] = ((), "unknown_train_category", monotonic())
                else:
                    trips = tuple(materialize(train, row, sid, day) for sid, row in observed[tid])
                    scan.resolved[tid] = (trips, None, monotonic())
            except RequestBudgetExhausted:
                issues.add("request_budget_exceeded")
                break
            except TimetableError:
                issues.add("train_detail_unverified")
        trips = {}
        current = {tid: value for tid, value in scan.resolved.items() if value[2] >= cutoff}
        for resolved, issue, _observed_at in current.values():
            if issue:
                issues.add(issue)
            trips.update((trip.instance_id, trip) for trip in resolved)
        if observed.keys() - current.keys():
            issues.add("candidate_scan_pending")
        elif not issues and scan.completed_at is None:
            scan.completed_at = monotonic()
        return Schedule(tuple(trips.values()), not issues, tuple(sorted(issues)))

    async def corroborate_removals(
        self,
        profile: Profile,
        day: date,
        direction: str,
        missing: set[str],
        progress: dict,
        *,
        interval_seconds: float = 6 * 3600,
    ) -> set[str] | None:
        """Advance a persisted proof round without rechecking answered station pairs."""
        if direction == "forward":
            starts, ends = profile.origins, profile.destinations
        else:
            starts, ends = profile.destinations, profile.origins
        pairs = [(start, end) for start in starts for end in ends]
        batch = min(12, max(_PAIR_BATCH, ceil(len(pairs) / 6)))
        lifetime = max(
            _OBSERVATION_LIFETIME,
            min(7 * 86400, (ceil(len(pairs) / batch) + 1) * interval_seconds),
        )
        now = datetime.now(UTC).timestamp()
        if progress.get("missing") != sorted(missing):
            cutoff = progress.get("cutoff", 0)
            progress.clear()
            progress.update(missing=sorted(missing), cutoff=cutoff, pairs={}, cursor=0)
        checked = progress["pairs"]
        for key, proof in list(checked.items()):
            if proof["at"] < now - lifetime:
                del checked[key]
        cursor = progress["cursor"]
        attempted = 0
        for offset in range(len(pairs)):
            index = (cursor + offset) % len(pairs)
            start, end = pairs[index]
            key = f"{start}:{end}"
            if key in checked:
                continue
            if attempted >= batch:
                break
            attempted += 1
            try:
                checked_at, ids = await self.direct(start, end, day, after=progress["cutoff"])
            except RequestBudgetExhausted:
                break
            except TimetableError:
                pass
            else:
                if checked_at > progress["cutoff"]:
                    checked[key] = {"at": checked_at, "present": sorted(ids & missing)}
            progress["cursor"] = (index + 1) % len(pairs)
        if len(checked) != len(pairs):
            return None
        absent = missing - set().union(*(proof["present"] for proof in checked.values()))
        completed = datetime.now(UTC).timestamp()
        progress.update(cutoff=completed, pairs={}, cursor=0)
        return absent


def _retrieve_error(task: asyncio.Task) -> None:
    if not task.cancelled():
        task.exception()


def _excluded_category(number: str) -> bool:
    # Observed out-of-range Shatryshche services, independently listed as ticketed trains.
    return number in {"855", "856", "859", "860"} or bool(_CITY_EXPRESS.fullmatch(number))


def _serves_profile(train: Train, profile: Profile) -> bool:
    """Check actual stop order before treating unknown categories as relevant."""
    origins, destinations = set(profile.origins), set(profile.destinations)
    seen_origins, seen_destinations = set(), set()
    for call in train.calls:
        if call.arrival is not None:
            if call.sid in destinations and seen_origins:
                return True
            if profile.reverse and call.sid in origins and seen_destinations:
                return True
        if call.departure is not None:
            if call.sid in origins:
                seen_origins.add(call.sid)
            if call.sid in destinations:
                seen_destinations.add(call.sid)
    return False
