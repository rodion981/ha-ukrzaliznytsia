from dataclasses import replace
from datetime import datetime, timedelta

import pytest

from custom_components.ukrzaliznytsia.model import StopTime, Trip
from custom_components.ukrzaliznytsia.operations import match_observations
from custom_components.ukrzaliznytsia.source_parser import KYIV
from custom_components.ukrzaliznytsia.vezemo import VezemoObservation, VezemoSnapshot

NOW = datetime(2026, 12, 13, 10, 0, tzinfo=KYIV)


def make_trip(origin="Київ-Пас. (Приміський)", name="one"):
    stops = (
        StopTime("1", 1, None, NOW - timedelta(hours=1), station_name=origin),
        StopTime("2", 2, NOW + timedelta(hours=1), None, station_name="Фастів"),
    )
    return Trip(name, name, "6001", NOW.date(), stops)


def make_row():
    return VezemoObservation(
        "6001",
        None,
        "Київ-Пас.",
        "Фастів",
        "delayed",
        (NOW + timedelta(hours=1)).time(),
        (NOW + timedelta(hours=1, minutes=20)).time(),
        20,
    )


def match(row, trips, published=NOW):
    return match_observations(VezemoSnapshot(published, NOW, (row,)), trips, NOW)


@pytest.mark.parametrize(
    "origin", ["Київ-Пас. (Приміський)", "Київ-Пас. (Північна)", "Київ-Пасажирський"]
)
def test_abbreviated_origin_matches_unique_active_forecast(origin):
    assert match(make_row(), [make_trip(origin)]).observations


@pytest.mark.parametrize("origin", ["Борщагівка", "Святошин", "Київ-Волинський"])
def test_other_kyiv_stations_do_not_match(origin):
    assert not match(make_row(), [make_trip(origin)]).observations


def test_forecast_requires_date_route_time_window_and_unique_instance():
    row, trip = make_row(), make_trip()
    for invalid in (
        replace(row, service_date=NOW.date() - timedelta(days=1)),
        replace(row, destination="Ірпінь"),
        replace(row, planned_terminal=(NOW + timedelta(hours=2)).time()),
        replace(row, expected_terminal=(NOW + timedelta(hours=2)).time()),
    ):
        assert not match(invalid, [trip]).observations
    assert not match(row, [trip], NOW - timedelta(hours=2)).observations
    result = match(row, [trip, make_trip(name="two")])
    assert result.ambiguous == 1 and not result.observations


def test_cancellation_does_not_accept_abbreviated_origin():
    row = replace(make_row(), status="cancelled", service_date=NOW.date())
    assert not match(row, [make_trip()]).observations


@pytest.mark.parametrize(
    ("start", "end", "origin", "destination"),
    [
        ("з.п. Борщагівка", "Коростень", "Святошин", "Коростень"),
        ("Клавдієво", "з.п. Борщагівка", "Клавдієво", "Київ-Волинський"),
        ("Коростень", "Київ-Пас. (Приміський)", "Гракове", "Харків-Пас."),
    ],
)
def test_distinct_endpoints_stay_distinct_even_at_the_same_time(start, end, origin, destination):
    trip = make_trip(start)
    trip = replace(trip, stops=(trip.stops[0], replace(trip.stops[1], station_name=end)))
    row = replace(make_row(), origin=origin, destination=destination)
    assert not match(row, [trip]).observations


def test_shortened_route_diagnostics_are_not_a_forecast():
    trip = make_trip("Борщагівка")
    middle = StopTime("85", 2, NOW, NOW, station_name="Святошин")
    trip = replace(trip, stops=(trip.stops[0], middle, replace(trip.stops[1], sequence=3)))
    result = match(replace(make_row(), origin="Святошин"), [trip])
    assert not result.observations
    evidence = result.candidate_rejections["6001"][0]
    assert evidence["different_endpoints"] == ["origin"]
    assert evidence["terminal_time_matches"]
    assert evidence["ordered_stops_in_schedule"]
