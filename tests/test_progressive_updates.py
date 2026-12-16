"""Regression tests for constrained scans and restart-safe direct proof."""

import asyncio
import json
from datetime import UTC, date, datetime, time, timedelta
from unittest.mock import AsyncMock, Mock, patch

import pytest

from custom_components.ukrzaliznytsia.client import (
    RequestAllowance,
    RequestBudgetExhausted,
    TimetableClient,
    request_budget,
)
from custom_components.ukrzaliznytsia.model import Profile
from custom_components.ukrzaliznytsia.source_parser import BoardRow, Call, TimetableError, Train

DAY = date(2026, 12, 14)


def test_big_board_yields_a_partial_result_then_finishes():
    async def exercise():
        client = TimetableClient(Mock())
        profile = Profile("hub", "Hub", ("1",), ("2",))
        client.board = AsyncMock(
            return_value=tuple(
                BoardRow(str(index), "6601", None, time(8), DAY, DAY, "щоденно")
                for index in range(70)
            )
        )
        client.direct = AsyncMock(return_value=(1.0, frozenset({"69"})))
        client.train = AsyncMock(
            side_effect=lambda tid: Train(
                tid,
                "6601",
                (
                    Call(1, "1", None, time(8)),
                    Call(2, "2", time(9), None),
                ),
            )
        )
        first = await client.schedule(profile, DAY)
        assert not first.complete and len(first.trips) == 28
        assert first.trips[0].source_trip_id == "69"
        assert "candidate_scan_pending" in first.issues
        first_evidence = client.scan_evidence(profile, DAY, "6601")
        assert first_evidence["state"] == "recorded"
        assert len(first_evidence["candidates"]) == 8
        assert client.scan_evidence(profile, DAY, "6804")["state"] == "not_listed_in_scan"
        second = await client.schedule(profile, DAY)
        assert not second.complete and len(second.trips) == 56
        third = await client.schedule(profile, DAY)
        assert third.complete and len(third.trips) == 70
        assert client.train.await_count == 70
        assert client.direct.await_count == 2

    asyncio.run(exercise())


def test_pair_matrix_survives_budget_failure_and_restart():
    async def exercise():
        profile = Profile("matrix", "Matrix", ("1", "2", "3"), ("4", "5", "6"))
        missing = {"absent", "still_listed"}
        now = datetime.now(UTC).timestamp()
        seen = set()
        progress = {}
        first = TimetableClient(Mock())

        async def limited(start, end, *_args, **_kwargs):
            pair = (start, end)
            if len(seen) == 4:
                raise RequestBudgetExhausted("hourly cap")
            seen.add(pair)
            return now, {"still_listed"} if pair == ("1", "4") else set()

        first.direct = AsyncMock(side_effect=limited)
        assert await first.corroborate_removals(profile, DAY, "forward", missing, progress) is None
        assert len(progress["pairs"]) == len(seen) == 4

        progress = json.loads(json.dumps(progress))
        restored = TimetableClient(Mock())
        transient = [True]

        async def resumed(start, end, *_args, **_kwargs):
            pair = (start, end)
            assert pair not in seen
            if transient and pair == ("2", "5"):
                transient.pop()
                raise TimetableError("wrong pair heading")
            seen.add(pair)
            return now, set()

        restored.direct = AsyncMock(side_effect=resumed)
        assert (
            await restored.corroborate_removals(profile, DAY, "forward", missing, progress) is None
        )
        assert await restored.corroborate_removals(profile, DAY, "forward", missing, progress) == {
            "absent"
        }
        assert len(seen) == 9
        assert progress["pairs"] == {}

    asyncio.run(exercise())


def test_failed_candidates_do_not_starve_later_rows():
    async def exercise():
        client = TimetableClient(Mock())
        profile = Profile("hub", "Hub", ("1",), ("2",))
        client.board = AsyncMock(
            return_value=tuple(
                BoardRow(f"{index:03}", "6601", None, time(8), DAY, DAY, "щоденно")
                for index in range(29)
            )
        )
        client.direct = AsyncMock(return_value=(1.0, frozenset()))

        async def train(tid):
            if tid != "028":
                raise TimetableError("missing detail")
            return Train(tid, "6601", (Call(1, "1", None, time(8)), Call(2, "2", time(9), None)))

        client.train = train
        first = await client.schedule(profile, DAY)
        assert first.trips == () and not first.complete
        second = await client.schedule(profile, DAY)
        assert [trip.source_trip_id for trip in second.trips] == ["028"]
        assert not second.complete

    asyncio.run(exercise())


def test_failed_station_board_preserves_scan_progress():
    async def exercise():
        client = TimetableClient(Mock())
        profile = Profile("hub", "Hub", ("1",), ("2",))
        rows = tuple(
            BoardRow(str(index), "6601", None, time(8), DAY, DAY, "щоденно") for index in range(35)
        )
        client.board = AsyncMock(side_effect=[rows, TimetableError("offline"), rows])
        client.direct = AsyncMock(return_value=(1.0, frozenset()))
        client.train = AsyncMock(
            side_effect=lambda tid: Train(
                tid, "6601", (Call(1, "1", None, time(8)), Call(2, "2", time(9), None))
            )
        )
        assert len((await client.schedule(profile, DAY)).trips) == 28
        failed = await client.schedule(profile, DAY)
        assert not failed.complete and "station_board_unverified" in failed.issues
        assert len(failed.trips) == 35
        recovered = await client.schedule(profile, DAY)
        assert recovered.complete and len(recovered.trips) == 35
        assert client.train.await_count == 35

    asyncio.run(exercise())


def test_no_pending_candidates_does_not_hide_unverified_board_budget():
    async def exercise():
        client = TimetableClient(Mock())
        profile = Profile("hub", "Hub", ("1",), ("2",))
        client.board = AsyncMock(
            side_effect=RequestBudgetExhausted("refresh phase budget exhausted")
        )
        result = await client.schedule(profile, DAY)
        progress = client.progress(profile, DAY)
        assert not result.complete
        assert "station_board_unverified" in result.issues
        assert progress["pending"] == 0
        assert progress["board_total"] == progress["board_unverified"] == 1
        assert progress["board_budget_exhausted"] == 1
        assert progress["state"] == "deferred"

    asyncio.run(exercise())


def test_unknown_category_on_wrong_direction_does_not_block_completeness():
    async def exercise():
        client = TimetableClient(Mock())
        profile = Profile("hub", "Hub", ("1",), ("2",), reverse=False)
        client.board = AsyncMock(
            return_value=(BoardRow("100", "7001", time(8), time(8, 1), DAY, DAY, "щоденно"),)
        )
        client.train = AsyncMock(
            return_value=Train(
                "100",
                "7001",
                (
                    Call(1, "2", None, time(7)),
                    Call(2, "1", time(8), time(8, 1)),
                ),
            )
        )
        result = await client.schedule(profile, DAY)
        assert result.complete and not result.trips
        client._scans.clear()
        client.train.return_value = Train(
            "100",
            "7001",
            (
                Call(1, "1", None, time(8, 1)),
                Call(2, "2", time(9), None),
            ),
        )
        result = await client.schedule(profile, DAY)
        assert not result.complete and "unknown_train_category" in result.issues

    asyncio.run(exercise())


def test_scan_progress_restored_only_for_matching_scope_and_current_board():
    async def exercise():
        profile = Profile("hub", "Hub", ("1",), ("2",))
        rows = tuple(
            BoardRow(str(index), "6601", None, time(8), DAY, DAY, "щоденно") for index in range(35)
        )
        client = TimetableClient(Mock())
        client.board = AsyncMock(return_value=rows)
        client.direct = AsyncMock(return_value=(1.0, frozenset()))
        client.train = AsyncMock(
            side_effect=lambda tid: Train(
                tid, "6601", (Call(1, "1", None, time(8)), Call(2, "2", time(9), None))
            )
        )
        assert len((await client.schedule(profile, DAY)).trips) == 28
        saved = json.loads(json.dumps(client.export_scans(profile, [DAY])))
        restarted = TimetableClient(Mock())
        restarted.restore_scans(profile, saved)
        restarted.board = AsyncMock(return_value=rows)
        restarted.train = client.train
        restarted.direct = client.direct
        assert len((await restarted.schedule(profile, DAY)).trips) == 35
        assert client.train.await_count == 35
        other = TimetableClient(Mock())
        other.restore_scans(Profile("other", "Other", ("1",), ("3",)), saved)
        assert not other._scans
        changed = TimetableClient(Mock())
        changed.restore_scans(profile, saved)
        changed.board = AsyncMock(return_value=rows[:-1])
        changed.train = client.train
        changed.direct = client.direct
        assert len((await changed.schedule(profile, DAY)).trips) == 34

    asyncio.run(exercise())


def test_one_way_profiles_with_shared_smaller_anchor_keep_separate_scans():
    async def exercise():
        client = TimetableClient(Mock())
        outbound = Profile("a", "Outbound", ("1",), ("2", "3"), reverse=False)
        inbound = Profile("b", "Inbound", ("2", "3"), ("1",), reverse=False)
        client.board = AsyncMock(
            return_value=(BoardRow("100", "6601", None, time(8), DAY, DAY, "щоденно"),)
        )
        client.train = AsyncMock(
            return_value=Train(
                "100", "6601", (Call(1, "1", None, time(8)), Call(2, "2", time(9), None))
            )
        )
        assert len((await client.schedule(outbound, DAY)).trips) == 1
        result = await client.schedule(inbound, DAY)
        assert result.complete and not result.trips
        restarted = TimetableClient(Mock())
        restarted.restore_scans(inbound, client.export_scans(outbound, [DAY]))
        assert not restarted._scans

    asyncio.run(exercise())


def test_changed_board_still_revalidates_a_due_completed_scan():
    async def exercise():
        client = TimetableClient(Mock())
        profile = Profile("a", "Outbound", ("1",), ("2",), reverse=False)
        row = BoardRow("100", "6601", None, time(8), DAY, DAY, "щоденно")
        client.board = AsyncMock(return_value=(row,))
        client.train = AsyncMock(
            side_effect=lambda tid: Train(
                tid, "6601", (Call(1, "1", None, time(8)), Call(2, "2", time(9), None))
            )
        )
        with patch("custom_components.ukrzaliznytsia.client.monotonic", return_value=100):
            assert (await client.schedule(profile, DAY)).complete
        client.board.return_value = (
            row,
            BoardRow("101", "6601", None, time(8), DAY, DAY, "щоденно"),
        )
        client.train.reset_mock()
        with patch(
            "custom_components.ukrzaliznytsia.client.monotonic", return_value=100 + 7 * 3600
        ):
            assert (await client.schedule(profile, DAY)).complete
        assert {call.args[0] for call in client.train.await_args_list} == {"100", "101"}

    asyncio.run(exercise())


def test_direct_lookup_is_shared_between_profiles():
    async def exercise():
        client = TimetableClient(Mock())
        client._fetch = AsyncMock(return_value="HTML")
        profile_a = Profile("first", "First", ("1",), ("2",))
        profile_b = Profile("second", "Second", ("1",), ("2",))
        with patch(
            "custom_components.ukrzaliznytsia.client.parse_direct", return_value=frozenset()
        ):
            args = (DAY, "forward", {"missing"})
            results = await asyncio.gather(
                client.corroborate_removals(profile_a, *args, {}),
                client.corroborate_removals(profile_b, *args, {}),
            )
        assert results == [{"missing"}, {"missing"}]
        client._fetch.assert_awaited_once()

    asyncio.run(exercise())


def test_daily_polling_can_complete_the_pair_matrix():
    async def exercise():
        profile = Profile("matrix", "Matrix", ("1", "2", "3"), ("4", "5", "6"))
        progress = {}
        client = TimetableClient(Mock())
        start = datetime.combine(DAY, time(12), UTC)
        with patch("custom_components.ukrzaliznytsia.client.datetime") as clock:
            clock.now.return_value = start
            client.direct = AsyncMock(
                side_effect=lambda *args, **kwargs: (
                    clock.now.return_value.timestamp(),
                    frozenset(),
                )
            )
            assert (
                await client.corroborate_removals(profile, DAY, "forward", {"1"}, progress) is None
            )
            clock.now.return_value = start + timedelta(days=1, seconds=5)
            assert await client.corroborate_removals(profile, DAY, "forward", {"1"}, progress) == {
                "1"
            }
            assert client.direct.await_count == 9

    asyncio.run(exercise())


@pytest.mark.parametrize(("width", "cycles"), [(5, 5), (7, 6)])
def test_wide_pair_matrices_finish_at_daily_interval(width, cycles):
    async def exercise():
        profile = Profile(
            "matrix",
            "Matrix",
            tuple(str(i) for i in range(width)),
            tuple(str(i) for i in range(width, 2 * width)),
        )
        progress = {}
        client = TimetableClient(Mock())
        start = datetime.combine(DAY, time(12), UTC)
        with patch("custom_components.ukrzaliznytsia.client.datetime") as clock:
            client.direct = AsyncMock(
                side_effect=lambda *args, **kwargs: (
                    clock.now.return_value.timestamp(),
                    frozenset(),
                )
            )
            for offset in range(cycles):
                clock.now.return_value = start + offset * timedelta(days=1, seconds=5)
                result = await client.corroborate_removals(
                    profile, DAY, "forward", {"1"}, progress, interval_seconds=86400
                )
                assert result == ({"1"} if offset == cycles - 1 else None)
            assert client.direct.await_count == width * width

    asyncio.run(exercise())


def test_phase_allowance_leaves_budget_for_other_work():
    async def exercise():
        session = Mock()
        response = AsyncMock()
        response.__aenter__.return_value.status = 200

        async def data(_size):
            yield b"ok"

        response.__aenter__.return_value.content.iter_chunked = data
        session.get.return_value = response
        client = TimetableClient(session)
        with request_budget(RequestAllowance(1)):
            assert await client._fetch({"sid": "1"}) == "ok"
            try:
                await client._fetch({"sid": "2"})
            except RequestBudgetExhausted:
                pass
            else:
                raise AssertionError("phase did not enforce its allowance")
        with request_budget(RequestAllowance(1)):
            assert await client._fetch({"sid1": "1", "sid2": "2"}) == "ok"
        assert session.get.call_count == 2

    asyncio.run(exercise())
