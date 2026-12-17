"""Offline comparison. Set PYTHONPATH to an extracted tag or the working tree."""

import asyncio
import json
from collections import Counter
from datetime import date, datetime, time, timedelta
from types import SimpleNamespace
from unittest.mock import Mock, patch

from custom_components.ukrzaliznytsia import client as src
from custom_components.ukrzaliznytsia import coordinator as co
from custom_components.ukrzaliznytsia.operations import match_observations
from custom_components.ukrzaliznytsia.source_parser import KYIV, BoardRow, Call, Train
from custom_components.ukrzaliznytsia.vezemo import VezemoObservation, VezemoSnapshot

START = datetime(2026, 12, 13, 6, tzinfo=KYIV)


class Clock(datetime):
    @classmethod
    def now(cls, tz=None):
        return instant.astimezone(tz)


class Response:
    status = 200
    content = None

    def __init__(self, params):
        self.params = params
        self.content = self

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        pass

    async def iter_chunked(self, size):
        yield json.dumps(self.params).encode()


async def simulate(case, stations, horizon):
    global instant
    instant = START
    requests = Counter()
    hits = 0
    duplicates = 0
    seen = {}
    counts_by_hour = Counter()
    disk = {}
    due = dict.fromkeys(range(len(stations)), 0)
    first = full = near = None
    revision = False
    restored = None
    matches = []

    def get(url, params, **kwargs):
        nonlocal duplicates
        requests[index] += 1
        counts_by_hour[minute // 60] += 1
        key = tuple(sorted(params.items()))
        if "tid" in params:
            if minute - seen.get(key, -360) < 360 and not (
                revision and params["tid"].endswith("0000")
            ):
                duplicates += 1
            seen[key] = minute
        response = Response(params)
        if case == "offline" and minute < 60:
            response.status = 503
        return response

    def board(html, sid, day):
        count = 8 if sid == "88" else 72
        if case == "uz24" and sid == "1":
            count = 52
        if case == "budget":
            count = 136
        return tuple(
            BoardRow(
                f"{sid}0{i:03}",
                str(6000 + i),
                None,
                time(5, 5 if revision and not i else 0),
                START.date(),
                date(2027, 2, 1),
                "daily",
            )
            for i in range(count)
        )

    def train(html, tid):
        sid = tid[:-4]
        i = int(tid[-3:])
        return Train(
            tid,
            str(6000 + i),
            (
                Call(1, sid, None, time(5, 5 if revision and not i else 0), "Start"),
                Call(2, "82" if i < 5 else "9", time(14), None, "End"),
            ),
        )

    class Client(src.TimetableClient):
        async def _cached(self, key, ttl, load):
            nonlocal hits
            hits += int(key in self._cache and self._cache[key][0] > src.monotonic())
            return await super()._cached(key, ttl, load)

    entries = [
        SimpleNamespace(
            entry_id=str(i),
            title="fixture",
            disabled_by=None,
            data={"origins": [sid], "destinations": ["82"], "horizon": horizon},
        )
        for i, sid in enumerate(stations)
    ]
    hass = Mock()
    hass.data = {}
    hass.config_entries.async_entries.return_value = entries

    async def build():
        client = Client(SimpleNamespace(get=get))
        profiles = []
        for entry in entries:
            c = co.ProfileCoordinator(hass, entry, client)
            c.hass = hass
            c.update_interval = timedelta(hours=6)

            async def commit(payload, key=entry.entry_id):
                disk[key] = json.loads(json.dumps(payload))

            async def load(key=entry.entry_id):
                return disk.get(key)

            c._commit = commit
            c.store = SimpleNamespace(async_load=load)
            await c.restore()
            profiles.append(c)
        return profiles

    async def save_budget(value):
        disk["budget"] = value

    async def load_budget():
        return disk.get("budget")

    async def inline(fn, *args):
        return fn(*args)

    with (
        patch.object(src, "datetime", Clock),
        patch.object(co, "datetime", Clock),
        patch.object(src, "monotonic", lambda: 100000 + (instant - START).total_seconds()),
        patch.object(src, "parse_train", train),
        patch.object(src, "parse_board", board),
        patch.object(
            src, "parse_direct", lambda html, *args: frozenset({json.loads(html)["sid1"] + "0000"})
        ),
        patch.object(src.asyncio, "to_thread", inline),
        patch.object(src.asyncio, "sleep", inline_sleep),
        patch.object(
            co,
            "Store",
            return_value=SimpleNamespace(async_save=save_budget, async_load=load_budget),
        ),
        patch.object(co, "async_dispatcher_send"),
        patch.object(
            co.DataUpdateCoordinator,
            "__init__",
            lambda self, *args, **kw: setattr(self, "update_interval", kw["update_interval"]),
        ),
    ):
        profiles = await build()
        for minute in range(0, 721, 5):
            instant = START + timedelta(minutes=minute)
            if case == "midnight":
                instant += timedelta(hours=17)
            revision = case == "board" and minute >= 60 or case == "delay" and minute >= 360
            if minute == 60 and case == "restart":
                profiles = await build()
                restored = sum(len(s.resolved) for s in profiles[0].client._scans.values())
                due[0] = minute
            for index, c in enumerate(profiles):
                if minute < due[index]:
                    continue
                await c._async_update_data()
                due[index] = minute + c.update_interval.total_seconds() / 60
                if case == "delay" and minute in (0, 360):
                    obs = VezemoObservation(
                        "6000",
                        instant.date(),
                        "Start",
                        "End",
                        "delayed",
                        time(14),
                        time(14, 20),
                        20,
                    )
                    matches.append(
                        match_observations(
                            VezemoSnapshot(instant, instant, (obs,)),
                            c.cached[instant.date()],
                            instant,
                        ).counts["matched_trips"]
                    )
            if first is None and all(c.journeys(instant.date(), "forward") for c in profiles):
                first = minute
            if near is None and all(c.last_sync for c in profiles):
                near = minute
            if full is None and all(len(c.cached) >= horizon + 1 for c in profiles):
                full = minute
        total = sum(requests.values())
        before = sum(len(scan.resolved) for scan in profiles[0].client._scans.values())
        restarted = await build()
        after = sum(len(scan.resolved) for scan in restarted[0].client._scans.values())
        assert max(counts_by_hour.values()) <= 90
        results = (
            case,
            horizon,
            total,
            first,
            near,
            full,
            round(100 * hits / (hits + total)),
            len(json.dumps(disk).encode()),
            [requests[i] for i in range(len(entries))],
            restored,
            matches,
            duplicates,
            (before, after),
            max(counts_by_hour.values()),
        )
        print(*results, flush=True)
        return results


async def inline_sleep(*args):
    pass


async def main():
    for name, stations in [
        ("small", ["88"]),
        ("large", ["1"]),
        ("mixed", ["88", "1"]),
        ("shared", ["1", "1"]),
        ("five", list("12345")),
        ("restart", ["1"]),
        ("offline", ["1"]),
        ("budget", ["1"]),
        ("board", ["1"]),
        ("midnight", ["1"]),
        ("delay", ["88"]),
    ]:
        await simulate(name, stations, 3)
    for days in [7, 14, 30]:
        await simulate("horizon", ["1"], days)


if __name__ == "__main__":
    asyncio.run(main())
