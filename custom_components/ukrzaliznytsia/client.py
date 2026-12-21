"""Shared, rate-limited client for publicly exposed timetable pages."""

import asyncio
import json
import random
import re
from collections import Counter, deque
from collections.abc import Callable, Coroutine, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import asdict, dataclass, field
from datetime import UTC, date, datetime, time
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
    KYIV,
    BoardRow,
    Call,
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
_CAPS = {"near": 64, "far": 10, "proof": 16}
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
    owner: str = ""
    board_hours: int = 12


_ALLOWANCE: ContextVar[RequestAllowance | None] = ContextVar(
    "timetable_request_allowance", default=None
)


@contextmanager
def request_budget(allowance: RequestAllowance, *, reserve: int = 0) -> Iterator[None]:
    """Reserve a share of the hourly budget for the other refresh phases."""
    allowance.remaining -= reserve
    token = _ALLOWANCE.set(allowance)
    try:
        yield
    finally:
        _ALLOWANCE.reset(token)
        allowance.remaining += reserve


@dataclass
class CandidateScan:
    rows: dict[str, list[tuple[str, BoardRow]]]
    resolved: dict[str, tuple[tuple[Trip, ...], str | None, float]] = field(default_factory=dict)
    priority: set[str] = field(default_factory=set)
    attempted: dict[str, float] = field(default_factory=dict)
    completed_at: float | None = None
    started: float = field(default_factory=lambda: monotonic())
    advanced: float | None = None
    verified: float | None = None
    failures: Counter = field(default_factory=Counter)
    errors: dict[str, str] = field(default_factory=dict)
    issues: tuple[str, ...] = ()
    excluded: Counter = field(default_factory=Counter)
    board_errors: dict[str, str] = field(default_factory=dict)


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


_EDITION: ContextVar[tuple] = ContextVar("timetable_edition", default=())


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
        self._phase_requests: dict[str, deque[float]] = {phase: deque() for phase in _CAPS}
        self._scans: dict[tuple, CandidateScan] = {}
        self._locks: dict[tuple, tuple[asyncio.Lock, int]] = {}
        self.traffic = Counter()
        self.by_profile = Counter()
        self.errors = deque(maxlen=8)
        self._charges = deque()

        self._store_lock = asyncio.Lock()
        self._restored = False
        self.budget_store = None
        self._budget_loaded = False

    async def restore_budget(self):
        if self.budget_store is None or self._budget_loaded:
            return
        async with self._store_lock:
            if not self._budget_loaded:
                self._load_charges(await self.budget_store.async_load() or {})
                self._budget_loaded = True

    def _load_charges(self, raw):
        wall = datetime.now(UTC).timestamp()
        now = monotonic()
        for item in raw.get("charges", [])[:90]:
            try:
                stamp, phase, owner = item
                if isinstance(phase, str) and isinstance(owner, str) and 0 <= wall - stamp < 3600:
                    point = now - (wall - stamp)
                    self._charges.append((point, phase, owner))
                    self._requests.append(point)
                    if phase in self._phase_requests:
                        self._phase_requests[phase].append(point)
            except ValueError, TypeError:
                continue
        if isinstance(retry := raw.get("retry"), (int, float)):
            self._retry_at = max(self._retry_at, now + retry - wall)

    def _budget_state(self):
        self._trim()
        offset = datetime.now(UTC).timestamp() - monotonic()
        return {
            "charges": [(stamp + offset, phase, owner) for stamp, phase, owner in self._charges],
            "retry": self._retry_at + offset,
        }

    def _trim(self):
        cutoff = monotonic() - 3600
        for queue in (self._requests, *self._phase_requests.values()):
            while queue and queue[0] <= cutoff:
                queue.popleft()
        while self._charges and self._charges[0][0] <= cutoff:
            self._charges.popleft()

    def allowance(self, phase, owner, profiles, width=1):
        """Reserve a rolling share even when coordinators wake at different times."""
        self._trim()
        cap = _CAPS[phase]
        ids = sorted(set(profiles) | {owner})
        count = len(ids)
        slot = (ids.index(owner) - int(datetime.now(UTC).timestamp() // 3600)) % count
        quota = cap // count + int(slot < cap % count)
        spent = sum(1 for _, kind, pid in self._charges if (kind, pid) == (phase, owner))
        window = min(72, max(12, ceil(width * count / cap) * 2 + 2)) if phase == "far" else 3
        return RequestAllowance(max(0, quota - spent), phase, owner, window)

    def near_retry_delay(self, owner):
        """Wait for the oldest charged near request to leave the rolling hour."""
        stamps = [stamp for stamp, phase, pid in self._charges if phase == "near" and pid == owner]
        if not stamps:
            return 3600
        return min(3600, max(60, min(stamps) + 3601 - monotonic()))

    def near_board_reserve(self, profile, days, remaining):
        """Protect later near boards from detail requests if the boards fit together."""
        if len(days) < 2 or not remaining:
            return 0
        anchors = min((profile.origins, profile.destinations), key=len)
        # Board entries encode fetch time as expiry minus 72 hours.
        cutoff = monotonic() + (72 - 3) * 3600
        costs = [
            sum(
                not (entry := self._cache.get(("board", sid, day))) or entry[0] <= cutoff
                for sid in anchors
            )
            for day in days
        ]
        if sum(costs) < remaining:
            return sum(costs[1:])
        # Preserve cold-start progress, but protect later boards on refresh even
        # when the available quota cannot cover every board in this round.
        if any((scan := self._scan(profile, day)) and scan.verified is not None for day in days):
            return min(sum(costs[1:]), max(0, remaining - costs[0]))
        return 0

    def metrics(self):
        self._trim()
        return {
            "hourly": {
                phase: {"used": len(queue), "available": cap - len(queue)}
                for phase, queue, cap in (
                    ("total", self._requests, 90),
                    ("near", self._phase_requests["near"], 64),
                    ("far", self._phase_requests["far"], 10),
                    ("proof", self._phase_requests["proof"], 16),
                )
            },
            "requests": self.traffic["requests"],
            "cache_hits": self.traffic["hits"],
            "deduplicated": self.traffic["joined"],
            "by_profile": dict(self.by_profile),
            "active_requests": len(self._tasks),
            "active_tasks": len(self._locks),
            "deferred_scans": sum(bool(scan.issues) for scan in self._scans.values()),
            "cache_entries": len(self._cache),
            "scans": len(self._scans),
            "recent_errors": list(self.errors),
            "retry_seconds": max(0, ceil(self._retry_at - monotonic())),
        }

    async def checkpoint(self, store, *, restore=False):
        """One domain ledger. Wall timestamps survive monotonic clock resets."""
        async with self._store_lock:
            if restore and self._restored:
                return
            if restore:
                raw = await store.async_load() or {}
                now = monotonic()
                wall = datetime.now(UTC).timestamp()
                if self.budget_store is None:
                    self._load_charges(raw)
                for item in raw.get("details", [])[:512]:
                    try:
                        tid, number, first, last, days, until, stops = item
                        if not 0 < until - wall <= _COMPLETE_REVALIDATE:
                            continue
                        calls = tuple(
                            Call(
                                seq,
                                sid,
                                time.fromisoformat(a) if a else None,
                                time.fromisoformat(d) if d else None,
                                name,
                            )
                            for seq, sid, a, d, name in stops
                        )
                        if len(calls) < 2:
                            continue
                        version = (
                            number,
                            date.fromisoformat(first),
                            date.fromisoformat(last),
                            days,
                        )
                        self._cache["train", tid, version] = (
                            now + (until - wall),
                            Train(tid, number, calls),
                        )
                    except TypeError, ValueError, IndexError:
                        continue
                self._restored = True
                return
            self._trim()
            offset = datetime.now(UTC).timestamp() - monotonic()
            details = []
            for key, (until, value) in self._cache.items():
                if key[0] != "train" or not key[2] or until <= monotonic():
                    continue
                number, first, last, days = key[2]
                if value.number != number:
                    continue
                calls = [
                    (
                        c.sequence,
                        c.sid,
                        c.arrival.isoformat() if c.arrival else None,
                        c.departure.isoformat() if c.departure else None,
                        c.station_name,
                    )
                    for c in value.calls
                ]
                details.append(
                    (
                        key[1],
                        number,
                        first.isoformat(),
                        last.isoformat(),
                        days,
                        until + offset,
                        calls,
                    )
                )
            state = {} if self.budget_store is not None else self._budget_state()
            await store.async_save({"details": details, **state})

    def expire_before(self, today):
        """Drop unneeded dated evidence without interrupting an active scan."""
        for key in list(self._scans):
            if key[2] < today and key not in self._locks:
                del self._scans[key]
        for key in list(self._cache):
            if (key[0] in {"board", "direct"} and key[-1] < today) or self._cache[key][
                0
            ] <= monotonic():
                del self._cache[key]

    def _prune(self):
        limit = max(64, 32 * len(self.by_profile))
        while len(self._scans) > limit:
            key = next((k for k in self._scans if k not in self._locks), None)
            if key is None:
                break
            del self._scans[key]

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
                    "started": wall - now + scan.started,
                    "advanced": wall - now + scan.advanced if scan.advanced is not None else None,
                    "verified": wall - now + scan.verified if scan.verified is not None else None,
                    "failures": dict(scan.failures),
                    "errors": scan.errors.copy(),
                    "issues": list(scan.issues),
                    "excluded": dict(scan.excluded),
                    "board_errors": scan.board_errors.copy(),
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

    def _scan(self, profile, day):
        a, b = profile.origins, profile.destinations
        key = (
            *sorted((tuple(sorted(a)), tuple(sorted(b))), key=len),
            day,
            profile.reverse,
            len(a) <= len(b),
        )
        return self._scans.get(key)

    def can_prepare_details(self, profile, day):
        """Only split boards that can finish in two batches, without speculative extra rounds."""
        scan = self._scan(profile, day)
        return bool(
            scan
            and scan.completed_at is not None
            and not scan.issues
            and _DETAIL_BATCH < len(scan.rows) <= 2 * _DETAIL_BATCH
        )

    async def prepare_details(self, profile, day):
        """Warm only expired editions. The next board read still validates every candidate."""
        scan = self._scan(profile, day)
        budget = _ALLOWANCE.get()
        if not scan or not budget or budget.phase != "near":
            return
        limit = min(_DETAIL_BATCH, len(scan.rows) - _DETAIL_BATCH, budget.remaining)
        for tid, entries in sorted(scan.rows.items()):
            if limit <= 0 or budget.remaining <= 0:
                break
            row = entries[0][1]
            version = (row.number, row.valid_from, row.valid_until, row.operating_days)
            key = ("train", tid, version)
            if (cached := self._cache.get(key)) and cached[0] > monotonic():
                continue
            token = _EDITION.set(version)
            try:
                await self.train(tid)
            except TimetableError:
                break  # Optional work must respect backoff and leave the scan unchanged.
            finally:
                _EDITION.reset(token)
            limit -= 1

    def progress(self, profile, day, details=False):
        """Summarize one dated anchor shared by both travel directions."""
        scan = self._scan(profile, day)
        if scan is None:
            return {"state": "not_scanned", "anchor_date": day.isoformat()}
        now = monotonic()
        offset = datetime.now(UTC).timestamp() - now

        def stamp(value):
            return (
                datetime.fromtimestamp(value + offset, UTC).isoformat()
                if value is not None
                else None
            )

        states = Counter()
        candidates = []
        for tid, entries in scan.rows.items():
            resolved = scan.resolved.get(tid)
            state = "pending"
            if resolved and resolved[2] >= now - _OBSERVATION_LIFETIME:
                state = resolved[1] or ("materialized" if resolved[0] else "outside_profile")
            states[state] += 1
            if details and len(candidates) < 256:
                candidates.append(
                    {
                        "source_trip_id": tid,
                        "number": entries[0][1].number,
                        "state": state,
                        "failures": scan.failures[tid],
                        "error": scan.errors.get(tid),
                    }
                )
        exclusions = dict(scan.excluded)
        for name in ("outside_profile", "outside_suburban_scope"):
            if states[name]:
                exclusions[name] = states[name]
        return {
            "anchor_date": day.isoformat(),
            "total": len(scan.rows),
            "prefiltered_rows": sum(scan.excluded.values()),
            "checked": len(scan.rows) - states["pending"],
            "pending": states["pending"],
            "materialized": states["materialized"],
            "unknown_category": states["unknown_train_category"],
            "unknown_numbers": sorted(
                {
                    scan.rows[tid][0][1].number
                    for tid, v in scan.resolved.items()
                    if v[1] == "unknown_train_category"
                }
            )[:12],
            "excluded": sum(exclusions.values()),
            "exclusion_reasons": exclusions,
            "failed_attempts": sum(scan.failures.values()),
            "board_total": min(len(profile.origins), len(profile.destinations)),
            "board_unverified": len(scan.board_errors),
            "board_budget_exhausted": sum(
                "budget exhausted" in error for error in scan.board_errors.values()
            ),
            "board_errors": scan.board_errors.copy(),
            "started_at": stamp(scan.started),
            "last_progress": stamp(scan.advanced),
            "last_complete": stamp(scan.verified),
            "state": "deferred"
            if scan.issues
            else "complete"
            if scan.verified is not None
            else "scanning",
            "issues": list(scan.issues),
            **(
                {"candidates": candidates, "truncated": len(scan.rows) > len(candidates)}
                if details
                else {}
            ),
        }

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
                if key in self._locks:
                    continue
                rows = {}
                for tid, entries in raw["rows"].items():
                    if not entries:
                        raise ValueError("empty candidate evidence")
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
                        if issue not in (None, "unknown_train_category", "outside_suburban_scope"):
                            raise ValueError("invalid saved scan issue")
                        trips = tuple(_load_trip(item) for item in value["trips"])
                        if any(trip.source_trip_id != tid for trip in trips):
                            raise ValueError("invalid saved scan trip")
                        if issue == "unknown_train_category" and tid in {"29911", "29539", "30122"}:
                            continue
                        scan.resolved[tid] = (trips, issue, now - age)
                for name in ("started", "advanced", "verified"):
                    if raw.get(name) is not None:
                        setattr(scan, name, now - max(0, wall - float(raw[name])))
                scan.failures = Counter(raw.get("failures", {}))
                scan.errors = dict(raw.get("errors", {}))
                scan.excluded = Counter(raw.get("excluded", {}))
                scan.issues = tuple(raw.get("issues", ()))
                scan.board_errors = dict(raw.get("board_errors", {}))
                scan.priority = set(raw.get("priority", ())) & rows.keys()
                scan.attempted = {
                    tid: now - max(0, wall - float(at))
                    for tid, at in raw.get("attempted", {}).items()
                    if tid in rows
                }
                completed = raw.get("completed_at")
                if completed is not None:
                    scan.completed_at = now - max(0, wall - float(completed))
                existing = self._scans.get(key)
                if existing:

                    def latest(value):
                        return max(
                            (
                                t
                                for t in (value.advanced, value.verified, value.started)
                                if t is not None
                            ),
                            default=0,
                        )

                    if latest(existing) >= latest(scan):
                        continue
                self._scans[key] = scan
                self._prune()
            except KeyError, TypeError, ValueError, OverflowError:
                continue

    def _defer(self, retry_after: float = 0) -> None:
        self._failures += 1
        delay = min(1800, 10 * 2 ** min(self._failures - 1, 8)) + random.uniform(0, 4)
        self._retry_at = max(self._retry_at, monotonic() + max(delay, retry_after))

    async def _fetch(self, params: dict[str, str]) -> str:
        await self.restore_budget()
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
                    if allowance.remaining <= 0:
                        raise RequestBudgetExhausted("refresh phase budget exhausted")
                    if allowance.phase in self._phase_requests:
                        requests = self._phase_requests[allowance.phase]
                        while requests and requests[0] <= now - 3600:
                            requests.popleft()
                        if len(requests) >= _CAPS[allowance.phase]:
                            raise RequestBudgetExhausted("shared phase budget exhausted")
                        requests.append(now)
                    allowance.remaining -= 1
                self._requests.append(now)
                self.traffic["requests"] += 1
                owner = allowance.owner if allowance else ""
                self.by_profile[owner] += 1
                self._charges.append((now, allowance.phase if allowance else "", owner))
                self._next_start = now + 0.35
                if self.budget_store is not None:
                    self.budget_store.async_delay_save(self._budget_state, 5)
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
                    if response.status != 200 and self.budget_store is not None:
                        await self.budget_store.async_save(self._budget_state())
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
            self._cache[key] = self._cache.pop(key)
            self.traffic["hits"] += 1
            return entry[1]
        return await self._join(key, ttl, load, retry=True)

    async def _join(self, key, ttl, load, *, retry):
        joined = key in self._tasks
        allowance = _ALLOWANCE.get()
        if not joined:
            if allowance and not allowance.remaining:
                raise RequestBudgetExhausted("refresh phase budget exhausted")

            async def run():
                try:
                    result = await load()
                    self._cache.pop(key, None)
                    self._cache[key] = (monotonic() + ttl, result)
                    if len(self._cache) > 512:
                        self._cache.pop(next(iter(self._cache)))
                    return result
                except TimetableError as exc:
                    if not isinstance(exc, RequestBudgetExhausted):
                        self.errors.append(
                            {
                                "at": datetime.now(UTC).isoformat(),
                                "kind": key[0],
                                "reason": str(exc)[:120],
                            }
                        )
                    raise
                finally:
                    self._tasks.pop(key, None)

            task = asyncio.create_task(run())
            task.add_done_callback(_retrieve_error)
            self._tasks[key] = task
        else:
            self.traffic["joined"] += 1
        try:
            return await asyncio.shield(self._tasks[key])
        except RequestBudgetExhausted:
            if joined and retry and allowance and allowance.remaining:
                if (entry := self._cache.get(key)) and entry[0] > monotonic():
                    return entry[1]
                return await self._join(key, ttl, load, retry=False)
            raise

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

        far = bool((allowance := _ALLOWANCE.get()) and allowance.phase == "far")
        key = ("board", sid, day)
        # A common expiration encodes fetch time even when phases join in flight.
        hours = allowance.board_hours if far else 3
        if (entry := self._cache.get(key)) and entry[0] - monotonic() <= (72 - hours) * 3600:
            self._cache.pop(key)
        return await self._cached(key, 72 * 3600, load)

    async def train(self, tid: str) -> Train:
        async def load():
            html = await self._fetch({"tid": tid})
            return await asyncio.to_thread(parse_train, html, tid)

        return await self._cached(("train", tid, _EDITION.get()), _COMPLETE_REVALIDATE, load)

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
        a, b = profile.origins, profile.destinations
        key = (
            *sorted((tuple(sorted(a)), tuple(sorted(b))), key=len),
            day,
            profile.reverse,
            len(a) <= len(b),
        )
        lock, users = self._locks.get(key, (asyncio.Lock(), 0))
        self._locks[key] = (lock, users + 1)
        try:
            async with lock:
                return await self._schedule(profile, day)
        finally:
            users = self._locks[key][1] - 1
            if users:
                self._locks[key] = (lock, users)
            else:
                del self._locks[key]

    async def _schedule(self, profile, day):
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
        failed_anchors = {}
        excluded = Counter()
        for sid in anchors:
            try:
                for row in await self.board(sid, day):
                    if _excluded_category(row.number):
                        excluded["excluded_category"] += 1
                    else:
                        observed.setdefault(row.tid, []).append((sid, row))
            except TimetableError as exc:
                if isinstance(exc, RequestBudgetExhausted):
                    issues.add("request_budget_exceeded")
                issues.add("station_board_unverified")
                failed_anchors[sid] = str(exc)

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
            if previous:
                scan.verified = previous.verified
                scan.failures = Counter(
                    {tid: n for tid, n in previous.failures.items() if tid in observed}
                )
                scan.errors = {k: v for k, v in previous.errors.items() if k in observed}
                scan.priority = previous.priority.intersection(observed)
                if not due:
                    scan.advanced = previous.advanced
                    scan.started = previous.started
                for tid in previous.rows.keys() & observed.keys():
                    if observed[tid] != previous.rows[tid] and not failed_anchors:
                        for cache_key in list(self._cache):
                            if cache_key[:2] == ("train", tid) and not all(
                                any(
                                    c.sid == sid
                                    and (c.arrival, c.departure) == (r.arrival, r.departure)
                                    for c in self._cache[cache_key][1].calls
                                )
                                for sid, r in observed[tid]
                            ):
                                self._cache.pop(cache_key)
            if previous and not due:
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
            self._prune()
            if (
                len(observed) > _DETAIL_BATCH
                and not scan.priority
                and not failed_anchors
                and (not _ALLOWANCE.get() or day == datetime.now(KYIV).date())
            ):
                # Pair results guide order only: they cannot exclude late or missing entries.
                pairs = ((a, b) for a in anchors for b in sorted(opposite))
                for start, end in islice(pairs, 2):
                    for pair in ((start, end), (end, start)):
                        if (
                            len(anchors) > 1
                            and (budget := _ALLOWANCE.get())
                            and budget.phase == "near"
                            and budget.remaining <= 1
                        ):
                            break  # Keep the last request for a train, not a priority hint.
                        try:
                            _, ids = await self.direct(*pair, day)
                            scan.priority.update(ids)
                        except TimetableError:
                            continue
        elif due:
            scan.resolved.clear()
            scan.attempted.clear()
            scan.completed_at = None
            scan.started = monotonic()
        scan.board_errors = failed_anchors
        if not failed_anchors:
            scan.excluded = excluded
        new_details = 0
        cutoff = monotonic() - _OBSERVATION_LIFETIME
        outstanding = [
            tid for tid in observed if tid not in scan.resolved or scan.resolved[tid][2] < cutoff
        ]
        local = datetime.now(UTC).astimezone(KYIV)

        def proximity(tid):
            clock = observed[tid][0][1].departure or observed[tid][0][1].arrival
            if clock is None:
                return 86401
            return (
                (datetime.combine(day, clock, KYIV) - local).seconds
                if day == local.date()
                else clock.hour * 3600 + clock.minute * 60
            )

        for tid in sorted(
            outstanding,
            key=lambda tid: (
                tid in scan.attempted,
                scan.attempted.get(tid, 0),
                tid not in scan.priority,
                proximity(tid),
                tid,
            ),
        ):
            row = observed[tid][0][1]
            version = (row.number, row.valid_from, row.valid_until, row.operating_days)
            detail_key = ("train", tid, version)
            cached = self._cache.get(detail_key)
            needs_request = (
                not (cached and cached[0] > monotonic()) and detail_key not in self._tasks
            )
            if needs_request and new_details >= _DETAIL_BATCH:
                continue
            new_details += needs_request
            if needs_request and (allowance := _ALLOWANCE.get()) and not allowance.remaining:
                issues.add("request_budget_exceeded")
                continue
            try:
                token = _EDITION.set(version)
                try:
                    train = await self.train(tid)
                finally:
                    _EDITION.reset(token)
                if train.number != row.number:
                    raise TimetableError("train number changed")
                if (_SUBURBAN.fullmatch(train.number) or _known_external(train, row)) and any(
                    r.number != train.number
                    or not any(
                        c.sid == sid and (c.arrival, c.departure) == (r.arrival, r.departure)
                        for c in train.calls
                    )
                    for sid, r in observed[tid]
                ):
                    raise TimetableError("station and train stop times do not agree")
                if not _serves_profile(train, profile):
                    scan.resolved[tid] = ((), None, monotonic())
                elif _known_external(train, row):
                    scan.resolved[tid] = ((), "outside_suburban_scope", monotonic())
                elif not _SUBURBAN.fullmatch(train.number):
                    scan.resolved[tid] = ((), "unknown_train_category", monotonic())
                else:
                    trips = tuple(materialize(train, row, sid, day) for sid, row in observed[tid])
                    scan.resolved[tid] = (trips, None, monotonic())
            except RequestBudgetExhausted:
                issues.add("request_budget_exceeded")
                continue
            except TimetableError as exc:
                if monotonic() >= self._retry_at or "retry window" not in str(exc):
                    scan.attempted[tid] = monotonic()
                    scan.failures[tid] += 1
                    scan.errors[tid] = str(exc)
                self._cache.pop(detail_key, None)
                issues.add("train_detail_unverified")
            else:
                scan.advanced = monotonic()
                scan.errors.pop(tid, None)
        trips = {}
        current = {tid: value for tid, value in scan.resolved.items() if value[2] >= cutoff}
        for resolved, issue, _observed_at in current.values():
            if issue and issue != "outside_suburban_scope":
                issues.add(issue)
            trips.update((trip.instance_id, trip) for trip in resolved)
        if observed.keys() - current.keys():
            issues.add("candidate_scan_pending")
        elif not issues and scan.completed_at is None:
            scan.completed_at = monotonic()
        if not issues:
            scan.verified = monotonic()
        scan.issues = tuple(sorted(issues))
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


def _known_external(train: Train, row: BoardRow) -> bool:
    # Only these specific observed 8xx schedules fall outside our 6xxx scope.
    editions = {
        "29911": ("881", "82", "1"),
        "29539": ("882", "1", "82"),
        "30122": ("883", "82", "1"),
    }
    return editions.get(train.tid) == (train.number, train.calls[0].sid, train.calls[-1].sid) and (
        row.valid_from,
        row.valid_until,
    ) == (date(2026, 6, 28), date(2027, 12, 12))
