"""Personal journey and board contract using synthetic dates and no network."""

from dataclasses import replace
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest
from homeassistant.exceptions import ServiceValidationError

from custom_components.ukrzaliznytsia import services
from custom_components.ukrzaliznytsia.coordinator import ProfileCoordinator
from custom_components.ukrzaliznytsia.model import Profile, StopTime, Trip
from custom_components.ukrzaliznytsia.operational_profile import OperationalProfile
from custom_components.ukrzaliznytsia.operations import OperationalObservation, OperationalStatus
from custom_components.ukrzaliznytsia.planner import leave_at, plan
from custom_components.ukrzaliznytsia.sensor import _departure_board
from custom_components.ukrzaliznytsia.source_parser import KYIV

NOW = datetime(2026, 12, 14, 17, 50, tzinfo=KYIV)
P = Profile(
    "irpin",
    "Ірпінь ↔ Київ",
    ("88",),
    ("85", "1", "2"),
    15,
    3,
    True,
    {"88": 17, "85": 11, "1": 23, "2": 18},
)
NAMES = {
    "88": "Ірпінь",
    "85": "Святошин",
    "2": "Київ-Пас. (Приміський)",
    "1": "Київ-Пас. (Північна)",
}


def at(minutes):
    return NOW + timedelta(minutes=minutes)


def train(key, *calls):
    return Trip(
        key,
        key,
        "6601",
        at(calls[0][1]).date(),
        tuple(
            StopTime(s, i, at(m), at(m), station_name=NAMES.get(s, s))
            for i, (s, m) in enumerate(calls, 1)
        ),
    )


X = train("X", ("2", 10), ("85", 25), ("88", 55))
Y = train("Y", ("85", 30), ("88", 48))


def coordinator(*trips, profile=P):
    c = object.__new__(ProfileCoordinator)
    c.entry = SimpleNamespace(data={})
    c.profile = profile
    c.horizon = 2
    c.cached = {}
    for t in trips:
        c.cached.setdefault(t.stops[-1].arrival.date(), []).append(t)
    c.partial = {}
    c.disputed = set()
    c.removal_trips = {}
    c.listed_missing = {}
    c.anchor_status = {at(i * 1440).date(): "fresh" for i in range(3)}
    c.operations = None
    c.hass = SimpleNamespace(config=SimpleNamespace(language="uk"))
    return c


def call(c, mode, now=NOW, **kw):
    with patch.object(services, "datetime", wraps=datetime) as clock:
        clock.now.return_value = now
        return services._journey_response(
            c,
            {
                "direction": "reverse",
                "limit": 10,
                "mode": mode,
                "include_boarding_options": True,
                **kw,
            },
            find=mode != "next_scheduled",
        )


def test_distinct_decisions_and_same_number():
    c = coordinator(X, X, Y)
    for mode, instance, sid in [
        ("next_scheduled", "X", "2"),
        ("next_reachable", "X", "85"),
        ("earliest_arrival", "Y", "85"),
    ]:
        result = call(c, mode)
        assert result["total"] == 2
        (item,) = result["journeys"]
        assert item["instance_id"] == instance
        assert item["recommended"]["boarding_station_id"] == sid
    row = call(c, "next_reachable")["journeys"][0]
    assert row["recommended_leave_at"] == at(11).isoformat()
    assert [o["available"] for o in row["boarding_options"]] == [False, True]
    assert row["boarding_options"][0]["reason"] == "insufficient_time"
    assert call(c, "next_reachable", alternative_to="X")["journeys"][0]["instance_id"] == "Y"
    assert call(c, "next_reachable", arrive_by=at(47).time())["total"] == 0


@pytest.mark.parametrize(
    ("minute", "chosen", "available"),
    [
        (-12, "2", [True, True]),
        (-11, "2", [True, True]),
        (-10, "85", [False, True]),
        (11, "85", [False, True]),
        (12, "85", [False, False]),
    ],
)
def test_clock_and_exact_threshold(minute, chosen, available):
    c = coordinator(X)
    (row,) = _departure_board(c, "reverse", at(minute))[0]
    assert row["boarding_station_id"] == chosen
    assert row["walking_time"] == P.station_walk_minutes[chosen] + 3
    assert [o["available"] for o in row["boarding_options"]] == available
    assert bool(call(c, "next_reachable", at(minute))["total"]) == any(available)
    assert row["stop"] == NAMES[chosen]


def test_secondary_departure_schedules_board_refresh():
    from custom_components.ukrzaliznytsia import sensor

    c = coordinator(X)
    before = at(10) - timedelta(seconds=2)
    board = Mock()
    board._departures, _ = _departure_board(c, "reverse", before)
    row = board._departures[0]
    assert row["boarding_station_id"] == "85"
    assert row["boarding_options"][0]["reason"] == "insufficient_time"
    with (
        patch.object(sensor, "datetime", wraps=datetime) as clock,
        patch.object(sensor, "async_call_later") as later,
    ):
        clock.now.return_value = before
        sensor.DepartureBoardSensor._schedule_boundary(board)
        later.assert_called_once_with(board.hass, 2.01, board._tick)
    after = before + timedelta(seconds=later.call_args.args[1])
    updated = _departure_board(c, "reverse", after)[0][0]
    assert updated["boarding_station_id"] == "85"
    assert updated["boarding_options"][0]["reason"] == "departed"


def test_equal_walk_and_scheduled_mode():
    c = coordinator(X, profile=replace(P, station_walk_minutes={}))
    assert _departure_board(c, "reverse", NOW)[0][0]["boarding_station_id"] == "85"
    c.profile = replace(c.profile, board_primary="scheduled")
    assert _departure_board(c, "reverse", NOW)[0][0]["boarding_station_id"] == "2"
    c.profile = replace(P, station_walk_minutes={"85": 30})
    assert call(c, "next_reachable")["total"] == 0


def test_override_precedence_and_zero_minutes():
    c = coordinator(X)
    assert (
        call(c, "next_reachable", walk_minutes=0)["journeys"][0]["recommended"][
            "boarding_station_id"
        ]
        == "2"
    )
    result = call(c, "next_reachable", walk_minutes=90, station_walk_minutes={"85": 0})
    assert result["journeys"][0]["recommended_leave_at"] == at(22).isoformat()
    assert c.profile.station_walk_minutes["85"] == 11
    with pytest.raises(ServiceValidationError):
        call(c, "next_reachable", station_walk_minutes={"88": 2})
    with pytest.raises(ServiceValidationError):
        call(c, "earliest_arrival", date=NOW.date(), search_scope="horizon")


def test_overnight_global_arrival_and_board():
    a = train("A", ("85", 369), ("88", 390))
    b = train("B", ("85", 375), ("88", 384))
    c = coordinator(a, b)
    assert call(c, "all", at(340), sort="arrival")["journeys"][0]["instance_id"] == "A"
    assert (
        call(c, "all", at(340), sort="arrival", search_scope="horizon")["journeys"][0][
            "instance_id"
        ]
        == "B"
    )
    assert call(c, "earliest_arrival", at(340))["journeys"][0]["instance_id"] == "B"
    assert (
        call(c, "earliest_arrival", at(340), date=NOW.date())["journeys"][0]["instance_id"] == "A"
    )
    assert (
        call(c, "earliest_arrival", at(340), search_scope="first_day")["journeys"][0]["instance_id"]
        == "A"
    )
    c.anchor_status[at(375).date()] = "partial"
    assert call(c, "earliest_arrival", at(340))["search_status"] == "partial"
    z = train("Z", ("2", 369), ("85", 383), ("88", 401))
    c = coordinator(z)
    for mode in ("next_scheduled", "next_reachable"):
        assert len(call(c, mode, at(340))["journeys"][0]["boarding_options"]) == 2
        assert len(call(c, mode, at(340), date=NOW.date())["journeys"][0]["boarding_options"]) == 1
    rows, _ = _departure_board(c, "reverse", at(360))
    assert len(rows) == 1 and rows[0]["boarding_station_id"] == "85"
    assert len(rows[0]["boarding_options"]) == 2
    assert (
        call(c, "next_reachable", at(360))["journeys"][0]["recommended_leave_at"]
        == at(369).isoformat()
    )


def test_pair_scope_and_repeated_visits():
    p = Profile("x", "Example", ("B", "D"), ("A", "C"), 0, 0)
    t = train("loop", ("A", 1), ("B", 3), ("C", 6), ("A", 7), ("D", 9))
    c = coordinator(t, profile=p)
    row = call(c, "next_reachable", arrive_by=at(5).time())["journeys"][0]
    options = row["boarding_options"]
    assert [(o["sequence"], [a["sequence"] for a in o["arrival_options"]]) for o in options] == [
        (1, [2, 5]),
        (3, [5]),
        (4, [5]),
    ]
    assert options[1]["reason"] == "no_arrival_before_deadline"
    assert [a["meets_deadline"] for a in options[0]["arrival_options"]] == [True, False]
    board = _departure_board(c, "reverse", at(2))[0][0]
    assert [a["station_id"] for a in board["arrival_options"]] == ["D"]


def test_live_eta_expiry_and_cancellation():
    c = coordinator(X, Y)
    ops = object.__new__(OperationalProfile)
    ops.feed_status = Mock(return_value="fresh")
    c.operations = ops
    eta = OperationalObservation(
        "Y",
        "6601",
        NOW.date(),
        ("Святошин", "Ірпінь"),
        OperationalStatus.DELAYED,
        NOW,
        NOW,
        at(5),
        "test",
        "88",
        2,
        at(48),
        at(62),
        delay_minutes=14,
    )
    ops.items = {eta.key: eta}
    assert call(c, "earliest_arrival")["journeys"][0]["instance_id"] == "X"
    y = _departure_board(c, "reverse", NOW)[0][1]
    assert "delay_minutes" not in y and "expected_departure" not in y
    assert y["boarding_options"][0]["arrival_options"][0]["delay_minutes"] == 14
    assert y["expected_arrival"] == at(62).isoformat()
    assert call(c, "earliest_arrival", at(5))["journeys"][0]["instance_id"] == "Y"
    ops.items = {eta.key: replace(eta, expected_arrival=at(1))}
    impossible = call(c, "earliest_arrival")["journeys"][0]
    assert impossible["expected_arrival"] is None
    assert impossible["forecast_rejection"] == "before_departure"
    cancelled = replace(
        eta,
        sequence=None,
        station_id=None,
        expected_arrival=None,
        status=OperationalStatus.CANCELLED,
    )
    ops.items = {cancelled.key: cancelled}
    assert call(c, "earliest_arrival")["total"] == 1
    y = _departure_board(c, "reverse", NOW)[0][1]
    assert y["cancelled"] and y["boarding_options"][0]["reason"] == "cancelled"


def test_forward_single_and_buffer():
    t = train("I", ("88", 20), ("85", 33), ("2", 58))
    c = coordinator(t)
    row = _departure_board(c, "forward", NOW)[0][0]
    assert row["walking_time"] == 20 and len(row["arrival_options"]) == 2
    assert leave_at(P, t.stops[0]) == NOW
    single = replace(P, destinations=("85",))
    (group,) = plan((t,), single, day=NOW.date(), direction="forward", ready_at=NOW)
    assert len(group.journeys) == 1


def test_arrival_tie_break_keeps_legacy_priority():
    c = coordinator(train("T", ("2", 30), ("85", 40), ("88", 65)))
    assert call(c, "earliest_arrival")["journeys"][0]["recommended"]["boarding_station_id"] == "2"
    assert (
        call(c, "all", sort="arrival")["journeys"][0]["recommended"]["boarding_station_id"] == "85"
    )


def test_last_boarding_exact_second_and_overnight_alternative():
    slow = train("slow", ("85", 369), ("88", 403))
    fast = train("fast", ("85", 373), ("88", 392))
    c = coordinator(slow, fast)
    deadline = leave_at(P, slow.stops[0])
    assert call(c, "next_reachable", deadline)["journeys"][0]["instance_id"] == "slow"
    assert (
        call(c, "next_reachable", deadline + timedelta(seconds=1))["journeys"][0]["instance_id"]
        == "fast"
    )
    assert call(c, "earliest_arrival", deadline)["journeys"][0]["instance_id"] == "fast"
    ops = object.__new__(OperationalProfile)
    ops.feed_status = Mock(return_value="fresh")
    cancelled = OperationalObservation(
        "fast",
        "6601",
        fast.service_date,
        ("Святошин", "Ірпінь"),
        OperationalStatus.CANCELLED,
        deadline,
        deadline,
        at(400),
        "test",
    )
    ops.items = {cancelled.key: cancelled}
    c.operations = ops
    assert call(c, "earliest_arrival", deadline)["journeys"][0]["instance_id"] == "slow"
    assert call(c, "next_reachable", deadline + timedelta(seconds=1))["total"] == 0
