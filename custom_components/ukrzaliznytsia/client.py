"""Shared, rate-limited client for publicly exposed timetable pages."""

import asyncio
import json
import random
import re
from collections import deque
from collections.abc import Callable, Coroutine, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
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
        issues = set()
        observed: dict[str, list[tuple[str, BoardRow]]] = {}
        for sid in anchors:
            try:
                for row in await self.board(sid, day):
                    if not _excluded_category(row.number):
                        observed.setdefault(row.tid, []).append((sid, row))
            except TimetableError:
                issues.add("station_board_unverified")

        key = (tuple(sorted(anchors)), tuple(sorted(opposite)), day)
        scan = self._scans.get(key)
        if scan is None or scan.rows != observed:
            previous = scan
            scan = CandidateScan(observed)
            if previous:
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
                if not any(call.sid in opposite for call in train.calls):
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
        elif self._scans.get(key) is scan:
            self._scans.pop(key)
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
