"""Operational matching, timetable isolation, and durable event tests."""

import asyncio
from dataclasses import replace
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.dispatcher import async_dispatcher_connect

from custom_components.ukrzaliznytsia.model import Profile, StopTime, Trip
from custom_components.ukrzaliznytsia.operational_profile import OperationalProfile
from custom_components.ukrzaliznytsia.operations import OperationalStatus, match_observations
from custom_components.ukrzaliznytsia.planner import plan
from custom_components.ukrzaliznytsia.source_parser import KYIV
from custom_components.ukrzaliznytsia.vezemo import (
    VezemoObservation,
    VezemoSnapshot,
    VezemoStop,
    VezemoStopEvidence,
)

REF = datetime(2026, 12, 13, 0, 1, tzinfo=KYIV)
PROFILE = Profile("commute", "Ірпінь – Київ", ("88",), ("85", "2"), 15, 5)


def moment(minutes):
    return REF + timedelta(minutes=minutes)


def trip(name="trip", offset=0, number="6626"):
    stops = (
        StopTime("1", 1, None, moment(-80 + offset), station_name="Коростень"),
        StopTime("88", 2, moment(-30 + offset), moment(-29 + offset), station_name="Ірпінь"),
        StopTime("85", 3, moment(-14 + offset), moment(-13 + offset), station_name="Святошин"),
        StopTime("2", 4, moment(30 + offset), None, station_name="Київ-Пас. (Приміський)"),
    )
    return Trip(name, name, number, stops[0].departure.date(), stops)


def forecast(delay=30, *, station="СВЯТОШИН", passed=False):
    return VezemoObservation(
        "6626",
        None,
        "Коростень",
        "Київ-Пас. (Приміський)",
        "delayed",
        moment(30).time(),
        moment(30 + delay).time(),
        delay,
        (VezemoStop(station, moment(-14).time(), moment(-14 + delay).time(), delay, passed),),
        (VezemoStopEvidence("Київ-Пас.", None, None, None, True, True),),
    )


def cancelled(service_date):
    return VezemoObservation(
        "6626", service_date, "КОРОСТЕНЬ", "Київ-Пас. (Приміський)", "cancelled"
    )


def snapshot(*rows, seconds=0):
    return VezemoSnapshot(REF, REF + timedelta(seconds=seconds), rows)


def test_undated_delay_matches_one_active_instance_and_one_stop_across_midnight():
    prior, following = trip("prior"), trip("following", 1440)
    (reading,) = match_observations(snapshot(forecast()), [prior, following]).observations
    assert reading.instance_id == "prior"
    assert reading.service_date.day == 12
    assert reading.station_id == "85"
    assert reading.planned_arrival.date().day == 12
    assert reading.expected_arrival.date().day == 13
    assert reading.actual_arrival is None
    assert reading.attributes(moment(17))["operational_status"] == "stale"
    for row in (
        forecast(passed=True),
        forecast(station="ІРПІНЬ"),
        replace(forecast(), origin="Інша"),
    ):
        assert not match_observations(snapshot(row), [prior, following]).observations
    result = match_observations(snapshot(forecast()), [prior, trip("same-number")])
    assert result.ambiguous == 1 and not result.observations


def test_explicit_cancellation_is_date_specific_and_conflicts_fail_closed():
    prior, following = trip("prior"), trip("following", 1440)
    cancel = cancelled(following.service_date)
    (record,) = match_observations(snapshot(cancel), [prior, following]).observations
    assert record.instance_id == "following" and record.sequence is None
    assert record.status == OperationalStatus.CANCELLED
    assert not match_observations(
        snapshot(replace(cancel, service_date=None)), [prior]
    ).observations
    assert not match_observations(
        snapshot(replace(cancel, number="6625/6626")), [following]
    ).observations
    result = match_observations(
        snapshot(cancelled(prior.service_date), forecast(passed=True)), [prior]
    )
    assert result.conflicted_instances == {"prior"} and not result.observations
    result = match_observations(
        snapshot(cancelled(prior.service_date), forecast()),
        [prior],
        partial_only=frozenset({"prior"}),
    )
    assert result.by_number["6626"]["conflicting_status"] == 1 and not result.observations


def test_elapsed_terminal_forecast_still_conflicts_with_a_second_active_value():
    first = replace(forecast(30), stops=(), stop_evidence=())
    second = replace(forecast(40), stops=(), stop_evidence=())
    observed = VezemoSnapshot(moment(20), moment(62), (first, second))
    result = match_observations(observed, [trip()])
    assert not result.observations
    assert result.conflicted_keys == {("trip", 4)}
    assert result.reasons["conflicting_forecast"] == 1
    assert result.counts["rejected_observations"] == 2


def test_planner_leaves_departure_planned_and_uses_arrival_forecast_or_alternative():
    first = trip("first", 55)
    second = trip("second", 66, "6614")
    context = {"day": REF.date(), "direction": "forward", "ready_at": REF}
    planned = plan((first, second), PROFILE, **context)
    assert [group.trip.instance_id for group in planned] == ["first", "second"]
    assert (
        plan((first, second), PROFILE, excluded=frozenset({"first"}), **context)[0].trip == second
    )
    with_forecast = plan(
        (first, second),
        PROFILE,
        sort="arrival",
        expected_arrivals={("first", 3): moment(61)},
        **context,
    )
    assert with_forecast[0].trip == second
    first_option = with_forecast[1].recommended
    assert first_option.boarding.departure == first.stops[1].departure
    assert first_option.arrival.arrival == first.stops[2].arrival
    assert first_option.expected_arrival == moment(61)
    assert not plan(
        (first,),
        PROFILE,
        ready_at=moment(10),
        expected_arrivals={("first", 3): moment(61)},
        day=REF.date(),
        direction="forward",
    )


def test_committed_changes_restore_and_disappearing_rows_do_not_clear_them(tmp_path):
    async def run():
        hass = HomeAssistant(str(tmp_path))
        past, upcoming = trip(), trip("upcoming", 1440)
        coordinator = SimpleNamespace(
            hass=hass,
            profile=PROFILE,
            signal="schedule",
            scope=[["88"], ["2", "85"]],
            directions=("forward", "reverse"),
        )
        feed = SimpleNamespace(data=None, last_update_success=False)
        operations = OperationalProfile(coordinator, feed)
        operations._active = True
        operations._historical = {item.instance_id: item for item in (past, upcoming)}
        seen = []

        @callback
        def remember(event):
            seen.append(event)

        remove = async_dispatcher_connect(hass, operations.signal, remember)
        await operations._merge(snapshot(forecast()), REF)
        assert not seen and not operations.journal
        assert operations.observations_for(past, past.stops[1], REF) is None
        patch_write = patch.object(operations.store, "async_save", AsyncMock())
        with (
            patch_write,
            patch(
                "custom_components.ukrzaliznytsia.operational_profile.load_json", return_value={}
            ),
        ):
            assert not await operations._merge(snapshot(forecast(40), seconds=30), moment(1))
        assert not seen and not operations.journal
        assert await operations._merge(snapshot(forecast(40), seconds=30), moment(1))
        assert [event["event_type"] for event in seen] == ["train_delay_changed"]
        await operations._merge(snapshot(forecast(40), seconds=40), moment(1))
        await operations._merge(snapshot(seconds=50), moment(1))
        assert len(seen) == 1
        observation = operations.observations_for(past, past.stops[2], moment(1))
        assert observation is not None and observation.delay_minutes == 40
        await operations._merge(snapshot(cancelled(upcoming.service_date), seconds=55), moment(1))
        assert operations.cancellations([past, upcoming], moment(1)) == {"upcoming"}
        assert [item["event_type"] for item in operations.journal] == [
            "train_delay_changed",
            "train_cancelled",
        ]
        remove()
        await hass.async_stop(force=True)
        restarted_hass = HomeAssistant(str(tmp_path))
        coordinator.hass = restarted_hass
        restarted = OperationalProfile(coordinator, feed)
        await restarted.restore()
        assert restarted.items == operations.items
        assert restarted.journal == operations.journal
        assert [event["cursor"] for event in restarted.journal] == [1, 2]
        assert restarted.feed_status(moment(46)) == "stale"
        await restarted_hass.async_stop(force=True)

    asyncio.run(run())


def test_partial_cache_replay_revokes_previously_unique_match(tmp_path):
    async def run():
        hass = HomeAssistant(str(tmp_path))
        coordinator = SimpleNamespace(
            hass=hass, profile=PROFILE, scope=[], signal="schedule", directions=("forward",)
        )
        reading = snapshot(forecast())
        feed = SimpleNamespace(data=reading, last_update_success=True, last_success=REF)
        runtime = OperationalProfile(coordinator, feed)
        first = trip("partial")
        runtime._historical = {first.instance_id: first}
        runtime._partial_only = frozenset({first.instance_id})
        try:
            await runtime._merge(reading, REF)
            assert runtime.expected_arrivals([first], REF)
            runtime._historical["duplicate"] = trip("duplicate")
            await runtime._merge(reading, moment(1))
            assert not runtime.expected_arrivals([first], moment(1))
            assert runtime.diagnostics(moment(1), "6626")["train_reasons"] == {"ambiguous_match": 1}
            assert not runtime.journal
            wrong = replace(forecast(), origin="Інша", service_date=first.service_date)
            feed.data = snapshot(wrong, seconds=90)
            await runtime._merge(feed.data, moment(2))
            report = runtime.diagnostics(moment(2), include_rejections=True)
            assert report["forecast_ttl_seconds"] == 2700
            assert report["freshness_reason"] == "fresh"
            assert (
                runtime.diagnostics(moment(46), include_rejections=True)["freshness_reason"]
                == "expired_between_polls"
            )
            feed.data = snapshot(wrong, seconds=2800)
            assert (
                runtime.diagnostics(moment(48), include_rejections=True)["freshness_reason"]
                == "already_stale_at_fetch"
            )
            feed.last_update_success = False
            assert (
                runtime.diagnostics(moment(48), include_rejections=True)["freshness_reason"]
                == "fetch_failed"
            )
            feed.last_update_success = True
            feed.data = snapshot(wrong, seconds=90)
            assert report["publication_age_seconds"] == int(
                (moment(2) - feed.data.published_at).total_seconds()
            )
            assert report["publication_age_at_fetch_seconds"] == int(
                (feed.data.received_at - feed.data.published_at).total_seconds()
            )
            (sample,) = report["route_mismatch_samples"]
            assert sample["train_number"] == "6626"
            assert sample["schedule"]["origin"] == "Коростень"
            assert sample["operational"]["origin"] == "Інша"
            assert sample["different_endpoints"] == ["origin"]
            assert sample["ordered_stops_in_schedule"] is False
            assert sample["operational"]["service_date"] == first.service_date.isoformat()
            feed.data = snapshot(forecast(), seconds=130)
            assert not runtime.diagnostics(moment(3), include_rejections=True)[
                "route_mismatch_samples"
            ]
        finally:
            await hass.async_stop(force=True)

    asyncio.run(run())
