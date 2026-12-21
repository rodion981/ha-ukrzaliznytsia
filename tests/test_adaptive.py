"""Adaptive scheduler, legacy state and version boundaries."""

import asyncio
import json
from dataclasses import replace
from datetime import date, time, timedelta
from unittest.mock import AsyncMock, Mock, patch

import pytest

from custom_components.ukrzaliznytsia import client as source
from custom_components.ukrzaliznytsia.client import (
    RequestAllowance,
    RequestBudgetExhausted,
    TimetableClient,
    request_budget,
)
from custom_components.ukrzaliznytsia.coordinator import ProfileCoordinator, _midnight_reserve
from custom_components.ukrzaliznytsia.model import Profile
from custom_components.ukrzaliznytsia.source_parser import BoardRow, Call, Train
from scripts.replay import simulate

DAY = date(2026, 12, 13)
ROW = BoardRow("29539", "882", None, time(9, 19), date(2026, 6, 28), date(2027, 12, 12), "daily")
ROUTE = Train("29539", "882", (Call(1, "1", None, time(9, 19)), Call(2, "82", time(11, 53), None)))
PROFILE = Profile("north", "North", ("1",), ("82",))


def test_legacy_partial_rechecks_verified_edition_and_preserves_unrelated_work():
    async def check():
        client = TimetableClient(Mock())
        raw = {
            "anchors": ["1"],
            "opposite": ["82"],
            "reverse": True,
            "day": DAY.isoformat(),
            "anchor_is_origin": True,
            "rows": {},
            "resolved": {},
        }
        for tid in ("29539", "8"):
            raw["rows"][tid] = [
                {
                    "anchor": "1",
                    "tid": tid,
                    "number": "882",
                    "arrival": None,
                    "departure": "09:19:00",
                    "valid_from": "2026-06-28",
                    "valid_until": "2027-12-12",
                    "operating_days": "daily",
                }
            ]
            raw["resolved"][tid] = {
                "trips": [],
                "issue": "unknown_train_category" if tid == "29539" else None,
                "observed_at": source.datetime.now(source.UTC).timestamp(),
            }
        client.restore_scans(PROFILE, [raw])
        client.board = AsyncMock(return_value=(ROW, replace(ROW, tid="8")))
        client.train = AsyncMock(return_value=ROUTE)
        assert (await client.schedule(PROFILE, DAY)).complete
        client.train.assert_awaited_once_with("29539")
        info = client.progress(PROFILE, DAY)
        assert info["checked"] == 2 and info["exclusion_reasons"] == {
            "outside_profile": 1,
            "outside_suburban_scope": 1,
        }
        assert info["last_complete"] and "candidates" not in info
        client.board.return_value = (replace(ROW, valid_from=DAY),)
        assert "unknown_train_category" in (await client.schedule(PROFILE, DAY)).issues
        assert client.progress(PROFILE, DAY)["unknown_numbers"] == ["882"]

    asyncio.run(check())


def test_near_boards_keep_their_share_before_train_details():
    client = TimetableClient(Mock())
    profile = replace(
        PROFILE, origins=tuple(map(str, range(7))), destinations=tuple(map(str, range(7, 14)))
    )
    days = [DAY + timedelta(days=i) for i in range(4)]
    budget = RequestAllowance(32, "near")
    reserve = client.near_board_reserve(profile, days, budget.remaining)
    assert reserve == 21
    assert client.near_board_reserve(PROFILE, days, 32) == 3
    with request_budget(budget, reserve=reserve):
        assert budget.remaining == 11  # seven boards and at most four other requests
        budget.remaining -= 11
    assert budget.remaining == 21
    assert client.near_board_reserve(profile, days, 27) == 0
    now = source.monotonic()
    client._cache["board", "0", days[1]] = (now + 72 * 3600, ())
    client._cache["board", "1", days[1]] = (now + 68 * 3600, ())
    assert client.near_board_reserve(profile, days, 27) == 0
    assert client.near_board_reserve(profile, days, 28) == 20
    assert client.near_board_reserve(profile, days[-1:], 7) == 0


def test_wide_near_scan_verifies_boards_before_consuming_all_details():
    async def check():
        session = Mock()
        session.get.return_value = AsyncMock()
        response = session.get.return_value.__aenter__.return_value
        response.status = 200

        async def body(_):
            yield b"body"

        response.content.iter_chunked = body
        client = TimetableClient(session)
        profile = replace(PROFILE, origins=("1", "2"), destinations=("82", "83"))
        days = [DAY, DAY + timedelta(days=1)]
        budget = RequestAllowance(5, "near", "north")
        assert client.near_board_reserve(profile, days, 4) == 0
        with (
            patch.object(source, "parse_board", return_value=(ROW, replace(ROW, tid="29540"))),
            patch.object(source, "parse_train", return_value=ROUTE) as details,
            patch.object(source.asyncio, "sleep", new_callable=AsyncMock),
        ):
            for i, day in enumerate(days):
                reserve = client.near_board_reserve(profile, days[i:], budget.remaining)
                with request_budget(budget, reserve=reserve):
                    result = await client.schedule(profile, day)
                assert not result.complete
                assert "station_board_unverified" not in result.issues
                assert client.progress(profile, day)["board_unverified"] == 0
            details.assert_called_once()
            assert session.get.call_count == 5
            assert budget.remaining == 0

    asyncio.run(check())


def test_partial_near_reserve_after_verified_scan():
    client = TimetableClient(Mock())
    profile = replace(PROFILE, origins=("1", "2"), destinations=("82", "83"))
    days = [DAY + timedelta(days=i) for i in range(3)]
    assert client.near_board_reserve(profile, days, 5) == 0
    key = (("1", "2"), ("82", "83"), days[1], True, True)
    client._scans[key] = source.CandidateScan(rows={}, verified=source.monotonic())
    assert client.near_board_reserve(profile, days, 5) == 3
    assert client.near_board_reserve(profile, days, 2) == 0


def test_cross_phase_board_ttl_and_empty_owner():
    async def check():
        client = TimetableClient(Mock())
        client._fetch = AsyncMock(return_value="ok")

        async def read(phase, n):
            with request_budget(RequestAllowance(n, phase)):
                return await client.board("1", DAY)

        with (
            patch.object(source, "parse_board", return_value=(ROW,)),
            patch.object(source, "monotonic", return_value=100) as now,
        ):
            failed, ok = await asyncio.gather(
                read("far", 0), read("near", 1), return_exceptions=True
            )
            assert isinstance(failed, RequestBudgetExhausted) and ok == (ROW,)
            client._cache.clear()
            await asyncio.gather(read("far", 1), read("near", 1))
            assert client.metrics()["deduplicated"] == 1
            now.return_value += 4 * 3600
            await read("far", 1)
            assert client._fetch.await_count == 2
            await read("near", 1)
            assert client._fetch.await_count == 3

    asyncio.run(check())


def test_budget_restart_and_retry_after():
    async def check():
        session = Mock()
        session.get.return_value = AsyncMock()
        response = session.get.return_value.__aenter__.return_value
        response.status = 429
        response.headers = {"Retry-After": "600"}
        store = AsyncMock()
        store.async_load.return_value = {}
        store.async_delay_save = Mock()
        client = TimetableClient(session)
        client.budget_store = store
        with (
            request_budget(RequestAllowance(1, "near", "north")),
            pytest.raises(source.SourceUnavailable),
        ):
            await client._fetch({"sid": "1"})
        store.async_load.return_value = json.loads(json.dumps(store.async_save.await_args.args[0]))
        other = TimetableClient(session)
        other.budget_store = store
        with pytest.raises(source.SourceUnavailable, match="retry window"):
            await other._fetch({"sid": "1"})
        assert other.metrics()["hourly"]["near"]["used"] == 1
        assert other.allowance("near", "north", ["north"]).remaining == 63
        assert session.get.call_count == 1

    asyncio.run(check())


def test_edition_change_and_same_number_do_not_reuse_detail():
    async def check():
        client = TimetableClient(Mock())
        client.board = AsyncMock(return_value=(replace(ROW, number="6801"),))
        client._fetch = AsyncMock(return_value="ok")
        with patch.object(source, "parse_train", return_value=replace(ROUTE, number="6801")):
            for offset in range(2):
                result = await client.schedule(PROFILE, DAY + timedelta(days=offset))
                assert result.complete and result.trips[0].service_date == DAY + timedelta(
                    days=offset
                )
            client._fetch.assert_awaited_once()
            client.board.return_value = (replace(ROW, number="6801", operating_days="weekends"),)
            assert (await client.schedule(PROFILE, DAY)).trips[0].operating_days == "weekends"
            assert client._fetch.await_count == 2

    asyncio.run(check())


@pytest.mark.parametrize(
    ("case", "stations", "days"),
    [
        ("five", list("12345"), 3),
        ("restart", ["1"], 3),
        ("mixed", ["88", "1"], 3),
        ("horizon", ["1"], 30),
        ("delay", ["88"], 3),
        ("midnight", ["1"], 3),
        ("offline", ["1"], 3),
    ],
)
def test_bounded_replay(case, stations, days):
    result = asyncio.run(simulate(case, stations, days))
    _, _, total, first, near, full, _, _, counts, restored, matches, duplicates, recovered, peak = (
        result
    )
    assert recovered[0] == recovered[1] and peak <= 90
    assert first <= 60 and near <= 360 and full <= 720
    assert all(counts) and total <= 90 * 13
    if case == "five":
        assert max(counts) - min(counts) <= 3
    if case == "restart":
        assert restored > 0 and total < 192 and duplicates == 0
    if case == "delay":
        assert matches == [1, 1]


def test_full_board_cache_cannot_evict_all_details():
    async def check():
        client = TimetableClient(Mock())
        for index in range(512):
            client._cache["board", str(index), DAY] = (source.monotonic() + 72 * 3600, ())
        client._fetch = AsyncMock(return_value="body")
        with patch.object(source, "parse_train", return_value=ROUTE):
            await client.train("29539")
            await client.train("29539")
        assert len(client._cache) == 512
        client._fetch.assert_awaited_once()

    asyncio.run(check())


def test_multiple_waiters_can_recover_from_other_phase_limit():
    async def check():
        client = TimetableClient(Mock())
        client._phase_requests["far"].extend([source.monotonic()] * 10)
        client.session.get.return_value = AsyncMock()
        response = client.session.get.return_value.__aenter__.return_value
        response.status = 200

        async def body(_):
            yield b"body"

        response.content.iter_chunked = body

        async def read(phase):
            with request_budget(RequestAllowance(1, phase)):
                return await client.board("1", DAY)

        with patch.object(source, "parse_board", return_value=(ROW,)):
            result = await asyncio.gather(
                read("far"), read("near"), read("near"), return_exceptions=True
            )
        assert isinstance(result[0], RequestBudgetExhausted)
        assert result[1:] == [(ROW,), (ROW,)]
        client.session.get.assert_called_once()

    asyncio.run(check())


def test_large_board_preparation_uses_only_spare_quota_and_rechecks_all_rows():
    async def check():
        client = TimetableClient(Mock())
        rows = tuple(replace(ROW, tid=str(i), number="6601") for i in range(52))
        client.board = AsyncMock(return_value=rows)
        client.direct = AsyncMock(return_value=(0, frozenset()))
        calls = []

        async def train(tid):
            async def load():
                budget = source._ALLOWANCE.get()
                if budget:
                    if not budget.remaining:
                        raise RequestBudgetExhausted()
                    budget.remaining -= 1
                calls.append(tid)
                return replace(ROUTE, tid=tid, number="6601")

            return await client._cached(("train", tid, source._EDITION.get()), 21600, load)

        client.train = train
        with patch.object(source, "monotonic", return_value=10000) as clock:
            assert not (await client.schedule(PROFILE, DAY)).complete
            clock.return_value += 3600
            assert (await client.schedule(PROFILE, DAY)).complete
            assert client.can_prepare_details(PROFILE, DAY)
            scan = client._scan(PROFILE, DAY)
            verified = scan.verified
            clock.return_value += 21600 - 58 * 60
            budget = RequestAllowance(32, "near", "north")
            with request_budget(budget, reserve=5):
                await client.prepare_details(PROFILE, DAY)
            assert len(calls) == 52 + 24 and budget.remaining == 8
            assert scan.verified == verified and len(scan.resolved) == 52
            clock.return_value += 58 * 60
            with request_budget(RequestAllowance(32, "near", "north")):
                assert (await client.schedule(PROFILE, DAY)).complete
            assert len(calls) == 104 and scan.verified > verified
            assert client.board.await_count == 3

    asyncio.run(check())


def test_near_retry_uses_own_rolling_quota():
    client = TimetableClient(Mock())
    client._charges.extend([(30, "near", "other"), (100, "near", "north"), (3500, "near", "north")])
    with patch.object(source, "monotonic", return_value=3570):
        assert client.near_retry_delay("north") == 131
        assert client.near_retry_delay("none") == 3600


def test_two_profiles_recheck_52_candidates_without_reopening_completed_scans():
    refresh = ProfileCoordinator._async_update_data
    checks = []

    async def observe(coordinator):
        result = await refresh(coordinator)
        if tuple(coordinator.profile.origins) == ("1",):
            checks.append(bool(coordinator.deferred))
        return result

    with patch.object(ProfileCoordinator, "_async_update_data", observe):
        result = asyncio.run(simulate("uz24", ["88", "1"], 3))
    assert checks[0] and len(checks) >= 4 and not any(checks[1:])
    assert result[-3] == 0 and result[-1] <= 90


def test_midnight_reserve_keeps_a_full_board_round_and_one_detail():
    now = source.datetime.combine(DAY, time(23, 55), source.KYIV)
    assert _midnight_reserve(now, PROFILE, 4, 6) == 1
    assert _midnight_reserve(now, PROFILE, 4, 5) == 0
    assert _midnight_reserve(now + timedelta(minutes=5), PROFILE, 4, 32) == 0
    wide = replace(PROFILE, origins=("1", "2"), destinations=("82", "83"))
    assert _midnight_reserve(now, wide, 4, 11) == 2
    assert _midnight_reserve(now, wide, 4, 10) == 0
