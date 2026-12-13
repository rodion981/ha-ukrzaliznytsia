"""Departure board payload, data quality, and cache compatibility."""

from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from custom_components.ukrzaliznytsia.coordinator import ProfileCoordinator, _dump_trip, _load_trip
from custom_components.ukrzaliznytsia.model import Profile, StopTime, Trip
from custom_components.ukrzaliznytsia.planner import plan
from custom_components.ukrzaliznytsia.sensor import _BOARD, DepartureBoardSensor, _departure_board
from custom_components.ukrzaliznytsia.source_parser import KYIV

NOW = datetime(2026, 12, 14, 23, 50, tzinfo=KYIV)


def make_trip(instance, *stops):
    return Trip(
        instance,
        instance,
        "6614",
        stops[0][2].date(),
        tuple(
            StopTime(station, index, timestamp, timestamp, station_name=name)
            for index, (station, name, timestamp) in enumerate(stops, start=1)
        ),
    )


def board_source(trips, statuses=("fresh", "fresh")):
    profile = Profile("commute", "Demo", ("irpin",), ("sv", "kyiv"), 15, 5)
    coordinator = Mock(
        profile=profile, horizon=len(statuses), last_update_success=True, operations=None
    )
    coordinator.journeys.side_effect = lambda day, direction: plan(
        trips, profile, day=day, direction=direction
    )
    coordinator.direction_status.side_effect = lambda day, _: statuses[(day - NOW.date()).days]
    coordinator.search_status.side_effect = lambda *args: ProfileCoordinator.search_status(
        coordinator, *args
    )
    return coordinator


def test_board_is_planned_only_and_keeps_all_arrivals_for_selected_boarding():
    trip = make_trip(
        "uz:example",
        ("irpin", "Ірпінь", NOW + timedelta(minutes=5)),
        ("sv", "Святошин", NOW + timedelta(minutes=20)),
        ("kyiv", "Київ-Пасажирський", NOW + timedelta(minutes=40)),
    )
    coordinator = board_source((trip, trip))
    rows, status = _departure_board(coordinator, "forward", NOW)
    assert status == "fresh"
    (row,) = rows
    assert row == {
        "line": "6614",
        "destination": "Святошин",
        "planned_departure": "2026-12-14T23:55:00+02:00",
        "type": "suburban",
        "boarding_station": "Ірпінь",
        "arrival_time": "2026-12-15T00:10:00+02:00",
        "arrival_options": [
            {
                "station_id": "sv",
                "station": "Святошин",
                "arrival_time": "2026-12-15T00:10:00+02:00",
            },
            {
                "station_id": "kyiv",
                "station": "Київ-Пасажирський",
                "arrival_time": "2026-12-15T00:30:00+02:00",
            },
        ],
        "instance_id": "uz:example",
        "walking_time": 20,
    }
    assert not plan((trip,), coordinator.profile, day=NOW.date(), direction="forward", ready_at=NOW)


def test_board_uses_later_boarding_after_midnight_and_sorts_the_bounded_list():
    trip = make_trip(
        "through",
        ("kyiv", "Київ-Пасажирський", NOW - timedelta(minutes=1)),
        ("sv", "Святошин", NOW + timedelta(minutes=17)),
        ("irpin", "Ірпінь", NOW + timedelta(minutes=28)),
    )
    other = [
        make_trip(
            f"later:{minute}",
            ("kyiv", "Київ-Пасажирський", NOW + timedelta(minutes=minute)),
            ("irpin", "Ірпінь", NOW + timedelta(minutes=minute + 15)),
        )
        for minute in reversed(range(19, 33))
    ]
    rows, status = _departure_board(board_source((trip, *other)), "reverse", NOW)
    assert status == "fresh"
    assert [row["instance_id"] for row in rows] == [
        "through",
        *(f"later:{i}" for i in range(19, 26)),
    ]
    assert rows[0]["boarding_station"] == "Святошин"
    assert rows[0]["planned_departure"] == "2026-12-15T00:07:00+02:00"


@pytest.mark.parametrize("quality", ["fresh", "partial", "stale", "unavailable"])
def test_board_preserves_quality_of_empty_results(quality, monkeypatch):
    monkeypatch.setattr(
        "custom_components.ukrzaliznytsia.sensor.datetime", SimpleNamespace(now=lambda _: NOW)
    )
    sensor = DepartureBoardSensor(board_source((), (quality,)), _BOARD, "forward")
    assert sensor.unique_id == "commute_forward_departures"
    assert sensor.available is (quality != "unavailable")
    assert sensor.native_value == (None if quality == "partial" else 0)
    assert sensor.extra_state_attributes == {
        "departures": [],
        "schedule_status": quality,
        "operational_status": "unknown",
    }
    assert "departures" in sensor._unrecorded_attributes


def test_old_snapshots_and_new_station_names_can_share_the_cache():
    trip = make_trip(
        "legacy", ("irpin", "Ірпінь", NOW), ("sv", "Святошин", NOW + timedelta(minutes=10))
    )
    stored = _dump_trip(trip)
    assert _load_trip(stored) == trip
    for stop in stored["stops"]:
        del stop["station_name"]
    old_trip = _load_trip(stored)
    (row,), status = _departure_board(board_source((old_trip,), ("stale",)), "forward", NOW)
    assert status == "stale"
    assert row["boarding_station"] == "irpin" and row["destination"] == "sv"
