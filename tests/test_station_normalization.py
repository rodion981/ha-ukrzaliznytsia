"""Station matching regressions using the normalized 33-stop source capture."""

import json
from dataclasses import replace
from datetime import date, datetime, time
from pathlib import Path

import pytest

from custom_components.ukrzaliznytsia.model import StopTime, Trip
from custom_components.ukrzaliznytsia.operations import _station, match_observations
from custom_components.ukrzaliznytsia.source_parser import KYIV
from custom_components.ukrzaliznytsia.vezemo import (
    VezemoObservation,
    VezemoSnapshot,
    VezemoStop,
    VezemoStopEvidence,
)

DAY = date(2026, 12, 13)
NOW = datetime.combine(DAY, time(9, 40), KYIV)


@pytest.fixture
def captured():
    data = json.loads(
        (Path(__file__).parent / "fixtures" / "uz_6807.json").read_text(encoding="utf-8")
    )
    stops, estimates, evidence = [], [], []
    for sequence, (
        sid,
        name,
        arrival,
        departure,
        label,
        planned,
        expected,
        delay,
        passed,
        terminal,
    ) in enumerate(data["stops"], 1):
        arrival, departure, planned, expected = [
            time.fromisoformat(value) if value else None
            for value in (arrival, departure, planned, expected)
        ]
        stops.append(
            StopTime(
                sid,
                sequence,
                datetime.combine(DAY, arrival, KYIV) if arrival else None,
                datetime.combine(DAY, departure, KYIV) if departure else None,
                station_name=name,
            )
        )
        evidence.append(VezemoStopEvidence(label, planned, expected, delay, passed, terminal))
        if (
            planned
            and expected
            and delay
            and delay > 0
            and (expected.hour * 60 + expected.minute - planned.hour * 60 - planned.minute) % 1440
            == delay
        ):
            estimates.append(VezemoStop(label, planned, expected, delay, passed))
    trip = Trip("uz:2026-12-13:30206", "30206", "6807", DAY, tuple(stops))
    row = VezemoObservation(
        "6807",
        None,
        data["origin"],
        data["destination"],
        "delayed",
        time.fromisoformat(data["terminal_planned"]),
        time.fromisoformat(data["terminal_expected"]),
        data["terminal_delay"],
        tuple(estimates),
        tuple(evidence),
    )
    return trip, VezemoSnapshot(
        datetime.fromisoformat(data["published_at"]),
        datetime.fromisoformat(data["received_at"]),
        (row,),
    )


def test_real_6807_terminal_and_intermediate_forecasts_from_partial_schedule(captured):
    trip, snapshot = captured
    result = match_observations(snapshot, [trip], NOW, partial_only=frozenset({trip.instance_id}))
    assert len(trip.stops) == len(snapshot.observations[0].stop_evidence) == 33
    for stop, reading in zip(trip.stops, snapshot.observations[0].stop_evidence, strict=True):
        assert _station(stop.station_name) == _station(reading.station)
        assert (stop.arrival.time() if stop.arrival else None) == reading.planned_arrival
    arrivals = {item.station_id: item for item in result.observations}
    terminal = arrivals["1"]
    assert terminal.attributes(NOW)["operational_status"] == "delayed"
    assert terminal.delay_minutes == 44
    assert terminal.planned_arrival.isoformat() == "2026-12-13T11:21:00+02:00"
    assert terminal.expected_arrival.isoformat() == "2026-12-13T12:05:00+02:00"
    assert terminal.forecast_source == "station"
    assert {"28", "61"} <= arrivals.keys()
    assert trip.stops[-1].station_name == "з.п. Київ-Пас. (Північна)"
    expired = match_observations(snapshot, [trip], NOW.replace(minute=59))
    assert not expired.observations
    assert expired.candidate_rejections["6807"][0]["reason"] == "expired_observation"


@pytest.mark.parametrize(
    ("left", "right", "equal"),
    [
        ("  З．П．\u00a0Слобода‑Петрівка", "СЛОБОДА-ПЕТРІВКА", True),
        ("з. п. Польове", "ПОЛЬОВЕ", True),
        ("з.п. Чубинський", "ЧУБИНСЬКИЙ", True),
        ("з.п. Видубичі", "ВИДУБИЧІ", True),
        ("Марʼянівка", "МАР’ЯНІВКА", True),
        ("Ім. Георгія Кірпи", "Георгія Кірпи", False),
        ("з.п. Київ-Пас. (Північна)", "Київ-Пасажирський (Приміський)", False),
        ("з.п. Київ-Пас. (Північна)", "Київ-Волинський", False),
        ("з.п. Київ-Пас. (Північна)", "Київ-Деміївський", False),
    ],
)
def test_station_keys_are_conservative(left, right, equal):
    assert (_station(left) == _station(right)) is equal


def test_same_name_with_distinct_ids_and_equal_times_is_ambiguous(captured):
    trip, snapshot = captured
    terminal = replace(trip.stops[-1], station_id="1000")
    duplicate = replace(trip, instance_id="other", stops=(*trip.stops[:-1], terminal))
    result = match_observations(snapshot, [trip, duplicate], NOW)
    assert not result.observations and result.ambiguous == 1
    assert {c["instance_id"] for c in result.candidate_rejections["6807"]} == {
        trip.instance_id,
        "other",
    }
    midway = trip.stops[21]
    repeated = replace(midway, station_id="2000", sequence=1000)
    result = match_observations(
        snapshot, [replace(trip, stops=(*trip.stops[:22], repeated, *trip.stops[22:]))], NOW
    )
    assert all(
        reading.station_id not in {midway.station_id, repeated.station_id}
        for reading in result.observations
    )


def test_cancellation_normalization_and_partial_guard(captured):
    trip, snapshot = captured
    row = replace(snapshot.observations[0], service_date=DAY, status="cancelled")
    snapshot = replace(snapshot, observations=(row,))
    assert match_observations(snapshot, [trip], NOW).observations[0].status == "cancelled"
    partial = match_observations(snapshot, [trip], NOW, partial_only=frozenset({trip.instance_id}))
    assert not partial.observations
    denial = partial.candidate_rejections["6807"][0]
    assert denial["schedule"]["destination"] == "з.п. Київ-Пас. (Північна)"
    assert denial["operational"]["destination"] == "Київ-Пасажирський (Північна)"
    assert (
        denial["schedule"]["normalized_destination"]
        == denial["operational"]["normalized_destination"]
    )
    assert denial["reason"] == "cancellation_requires_complete_schedule"


def test_generic_kyiv_heading_cannot_guess_a_platform(captured):
    trip, snapshot = captured
    row = replace(snapshot.observations[0], destination="Київ-Пас.")
    for evidence in ((), (replace(row.stop_evidence[-1], station="Київ-Пас. (Приміський)"),)):
        generic = replace(row, stop_evidence=evidence)
        result = match_observations(replace(snapshot, observations=(generic,)), [trip], NOW)
        assert not result.observations
        sample = result.candidate_rejections["6807"][0]
        assert sample["reason"] == "route_mismatch"
        assert sample["service_date"] == trip.service_date.isoformat()
        assert sample["operational"]["service_date"] == (
            generic.service_date.isoformat() if generic.service_date else None
        )
    assert match_observations(replace(snapshot, observations=(row,)), [trip], NOW).observations
