"""Synthetic HTML fixture, planner integration and source degradation tests."""

import asyncio
import runpy
from datetime import date, datetime, time
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, Mock

import pytest
from bs4 import BeautifulSoup

from custom_components.ukrzaliznytsia.client import SourceUnavailable, TimetableClient, _retry_after
from custom_components.ukrzaliznytsia.model import Profile
from custom_components.ukrzaliznytsia.planner import plan
from custom_components.ukrzaliznytsia.source_parser import (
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

DAY = date(2026, 12, 14)
PROFILE = Profile("demo", "Irpin", ("88",), ("85", "2", "1"), walk_minutes=15)


def fixture(name):
    samples = runpy.run_path(str(Path(__file__).parent / "fixtures" / "timetable.py"))
    return samples["FIXTURES"][name]


def test_confirmed_board_and_direct_scope():
    board = parse_board(fixture("board-irpin"), "88", DAY)
    ids = {row.tid for row in board}
    assert ids == {"31141", "30318", "25751"}
    marked = fixture("board-irpin").replace(">6610</a>", ">6610</a><sup>1</sup>")
    assert (
        next(row.number for row in parse_board(marked, "88", DAY) if row.tid == "25751") == "6610"
    )
    direct = parse_direct(fixture("direct-and-transfers"), DAY)
    assert direct == {"31141", "25751"}
    assert direct <= ids and "29046" not in direct
    assert parse_direct(fixture("direct-and-transfers"), DAY, ("88", "85")) == direct
    with pytest.raises(TimetableError):
        parse_direct(fixture("direct-and-transfers"), DAY, ("85", "88"))
    assert parse_direct(fixture("direct-empty"), DAY) == frozenset()
    with pytest.raises(TimetableError):
        parse_direct(fixture("direct-empty").replace("Не знайдено маршрутів", "Порожньо"), DAY)
    with pytest.raises(TimetableError):
        parse_board(fixture("board-irpin"), "85", DAY)
    with pytest.raises(TimetableError):
        parse_board(
            fixture("board-irpin").replace("2026-12-14", "2027-05-14"), "88", date(2027, 5, 14)
        )


def test_synthetic_journeys_in_both_directions():
    board = {item.tid: item for item in parse_board(fixture("board-irpin"), "88", DAY)}
    trips = [
        materialize(parse_train(fixture(name), tid), board[tid], "88", DAY)
        for name, tid in (("train-6614", "31141"), ("train-6601", "30318"))
    ]
    (forward,) = plan(trips, PROFILE, day=DAY, direction="forward")
    (backward,) = plan(trips, PROFILE, day=DAY, direction="reverse")
    assert forward.trip.number == "6614"
    assert forward.recommended.boarding.station_name == "Станція 88"
    assert forward.recommended.arrival.station_name == "Станція 85"
    assert {stop.arrival.station_id: stop.arrival.arrival.time() for stop in forward.journeys} == {
        "85": time(11, 30),
        "2": time(11, 50),
    }
    assert backward.trip.number == "6601"
    assert {stop.boarding.station_id for stop in backward.journeys} == {"2", "85"}
    assert not plan(
        trips,
        PROFILE,
        day=DAY,
        direction="forward",
        ready_at=datetime(2026, 12, 14, 11, 20, tzinfo=KYIV),
    )
    assert not plan(
        trips, PROFILE, day=DAY, direction="forward", excluded=frozenset({forward.trip.instance_id})
    )


def test_damaged_rows_cannot_be_interpreted_as_fewer_trips_or_stops():
    board = BeautifulSoup(fixture("board-irpin"), "html.parser")
    row = board.select_one('a[href*="tid=31141"]').find_parent("tr")
    row.find("td").decompose()
    with pytest.raises(TimetableError):
        parse_board(str(board), "88", DAY)
    train = BeautifulSoup(fixture("train-6614"), "html.parser")
    row = train.select_one('table.td_center a[href*="sid=85"]').find_parent("tr")
    row.find_all("td", recursive=False)[-1].decompose()
    with pytest.raises(TimetableError):
        parse_train(str(train), "31141")


def test_calendar_boundary_materializes_previous_service_date():
    train = Train("1", "6600", (Call(1, "2", None, time(23, 56)), Call(2, "88", time(0, 9), None)))
    anchor = BoardRow(
        "1", "6600", time(0, 9), None, date(2026, 12, 1), date(2026, 12, 31), "щоденно"
    )
    trip = materialize(train, anchor, "88", DAY)
    assert trip.service_date == date(2026, 12, 13)
    assert trip.stops[-1].arrival.date() == DAY


def test_source_failure_is_partial_and_shared_requests_are_deduplicated():
    async def scenario():
        client = TimetableClient(Mock())
        loader = AsyncMock(return_value="parsed")
        values = await asyncio.gather(
            client._cached(("test",), 30, loader), client._cached(("test",), 30, loader)
        )
        assert values == ["parsed", "parsed"]
        loader.assert_awaited_once()
        client.board = AsyncMock(side_effect=TimetableError("bad HTML"))
        schedule = await client.schedule(PROFILE, DAY)
        assert not schedule.complete
        assert schedule.trips == ()

    asyncio.run(scenario())
    assert _retry_after("120") == 120


def test_retry_after_stops_subsequent_requests():
    async def scenario():
        session = Mock()
        response = MagicMock()
        response.__aenter__.return_value = Mock(status=429, headers={"Retry-After": "120"})
        session.get.return_value = response
        client = TimetableClient(session)
        with pytest.raises(SourceUnavailable, match="429"):
            await client._fetch({"sid": "88"})
        with pytest.raises(SourceUnavailable, match="retry window"):
            await client._fetch({"tid": "31141"})
        session.get.assert_called_once()

    asyncio.run(scenario())
