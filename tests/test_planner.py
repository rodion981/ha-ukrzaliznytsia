"""Domain tests run independently of an installed Home Assistant."""

import json
import unittest
from datetime import UTC, date, datetime, time, timedelta, tzinfo
from types import SimpleNamespace

import pytest

from custom_components.ukrzaliznytsia.model import Profile, StopTime, Trip
from custom_components.ukrzaliznytsia.planner import plan


class PlannerTests(unittest.TestCase):
    def setUp(self):
        self.day = date(2026, 1, 2)
        self.tz = UTC
        self.profile = Profile("p", "Home", ("a", "b"), ("c", "d"), 10, 5)

    def stop(self, station, sequence, hour, minute=0, **kwargs):
        moment = datetime(2026, 1, 2, hour, minute, tzinfo=self.tz)
        return StopTime(station, sequence, moment, moment, **kwargs)

    def trip(self, instance, *stops):
        return Trip(instance, "source", "42", self.day - timedelta(days=1), stops)

    def test_pairs_grouped_deduplicated_and_serializable(self):
        trip = self.trip(
            "1",
            self.stop("a", 1, 8),
            self.stop("b", 2, 8, 5),
            self.stop("c", 3, 8, 20),
            self.stop("d", 4, 8, 30),
        )
        groups = plan([trip, trip], self.profile, day=self.day, direction="forward")
        self.assertEqual(len(groups), 1)
        self.assertEqual(len(groups[0].journeys), 4)
        self.assertEqual(groups[0].recommended.boarding.station_id, "a")
        json.dumps(groups[0].to_dict())

    def test_boarding_day_service_date_reverse_and_exclusions(self):
        trip = self.trip("1", self.stop("c", 1, 8), self.stop("a", 2, 9))
        self.assertEqual(len(plan([trip], self.profile, day=self.day, direction="reverse")), 1)
        self.assertFalse(plan([trip], self.profile, day=self.day, direction="forward"))
        self.assertFalse(
            plan([trip], self.profile, day=self.day, direction="reverse", excluded=frozenset({"1"}))
        )

    def test_threshold_window_and_pickup_dropoff(self):
        trip = self.trip(
            "1",
            self.stop("a", 1, 8),
            self.stop("b", 2, 8, 15),
            self.stop("c", 3, 8, 30, dropoff=False),
            self.stop("d", 4, 8, 45),
        )
        now = datetime(2026, 1, 2, 8, tzinfo=self.tz)
        groups = plan(
            [trip],
            self.profile,
            day=self.day,
            direction="forward",
            ready_at=now,
            from_time=time(8, 15),
            to_time=time(8, 16),
            arrive_by=time(8, 45),
        )
        self.assertEqual(
            [(j.boarding.station_id, j.arrival.station_id) for j in groups[0].journeys],
            [("b", "d")],
        )
        self.assertFalse(
            plan(
                [trip],
                self.profile,
                day=self.day,
                direction="forward",
                ready_at=now,
                walk_minutes=31,
            )
        )

    def test_sort_changes_recommended_pair_and_group_order(self):
        one = self.trip(
            "1", self.stop("a", 1, 8), self.stop("b", 2, 8, 10), self.stop("c", 3, 8, 50)
        )
        two = self.trip("2", self.stop("a", 1, 8, 5), self.stop("c", 2, 8, 30))
        self.assertEqual(
            plan([one, two], self.profile, day=self.day, direction="forward")[0].trip.instance_id,
            "1",
        )
        self.assertEqual(
            plan([one, two], self.profile, day=self.day, direction="forward", sort="arrival")[
                0
            ].trip.instance_id,
            "2",
        )
        groups = plan([one, two], self.profile, day=self.day, direction="forward", sort="duration")
        self.assertEqual(groups[0].trip.instance_id, "2")
        self.assertEqual(groups[1].recommended.boarding.station_id, "b")

    def test_midnight_and_dst_elapsed_time(self):
        class FoldTimezone(tzinfo):
            def utcoffset(self, dt):
                return timedelta(hours=2 if dt.fold else 3)

            def dst(self, dt):
                return timedelta(0)

        tz = FoldTimezone()
        departure = datetime(2026, 10, 25, 3, 30, tzinfo=tz, fold=0)
        arrival = datetime(2026, 10, 25, 3, 30, tzinfo=tz, fold=1)
        trip = Trip(
            "1",
            "s",
            "1",
            date(2026, 10, 24),
            (StopTime("a", 1, None, departure), StopTime("c", 2, arrival, None)),
        )
        group = plan(
            [trip],
            self.profile,
            day=departure.date(),
            direction="forward",
            from_time=time(23),
            to_time=time(4),
        )[0]
        self.assertEqual(group.recommended.duration_seconds, 3600)

    def test_arrival_after_midnight(self):
        departure = datetime(2026, 1, 2, 23, 50, tzinfo=self.tz)
        arrival = datetime(2026, 1, 3, 0, 20, tzinfo=self.tz)
        trip = self.trip("1", StopTime("a", 1, None, departure), StopTime("c", 2, arrival, None))
        result = plan(
            [trip], self.profile, day=self.day, direction="forward", arrive_by=time(0, 20)
        )
        self.assertFalse(result)
        result = plan(
            [trip], self.profile, day=self.day, direction="forward", arrive_by_datetime=arrival
        )
        self.assertEqual(result[0].recommended.duration_seconds, 1800)
        self.assertFalse(
            plan(
                [trip],
                self.profile,
                day=self.day,
                direction="forward",
                arrive_by_datetime=arrival - timedelta(seconds=1),
            )
        )

    def test_deadline_dst_fold_and_validation(self):
        from zoneinfo import ZoneInfo

        tz = ZoneInfo("Europe/Kyiv")
        departure = datetime(2026, 10, 25, 3, 0, tzinfo=tz, fold=0)
        arrival = datetime(2026, 10, 25, 3, 30, tzinfo=tz, fold=1)
        trip = self.trip("fold", StopTime("a", 1, None, departure), StopTime("c", 2, arrival, None))
        kwargs = {"day": departure.date(), "direction": "forward"}
        self.assertFalse(plan([trip], self.profile, **kwargs, arrive_by=time(3, 30)))
        self.assertTrue(plan([trip], self.profile, **kwargs, arrive_by_datetime=arrival))
        with self.assertRaisesRegex(ValueError, "UTC offset"):
            plan([], self.profile, **kwargs, arrive_by_datetime=datetime(2026, 10, 25))
        with self.assertRaisesRegex(ValueError, "mutually exclusive"):
            plan([], self.profile, **kwargs, arrive_by=time(3), arrive_by_datetime=arrival)

    def test_service_deadline_schema_and_forwarding(self):
        pytest.importorskip("homeassistant")
        import voluptuous as vol

        from custom_components.ukrzaliznytsia.services import _journey_response, register_actions

        registered = {}
        hass = SimpleNamespace(
            services=SimpleNamespace(
                async_register=lambda domain, name, handler, **kw: registered.update(
                    {name: kw["schema"]}
                )
            )
        )
        register_actions(hass)
        schema = registered["find_journeys"]
        data = schema({"arrive_by_datetime": "2026-01-03T00:20:00+02:00"})
        self.assertIsNotNone(data["arrive_by_datetime"].utcoffset())
        with self.assertRaises(vol.Invalid):
            schema({"arrive_by_datetime": "2026-01-03T00:20:00"})
        with self.assertRaises(vol.Invalid):
            schema({"arrive_by": time(8, tzinfo=UTC)})
        with self.assertRaises(vol.Invalid):
            schema({"arrive_by": "23:00:00", "arrive_by_datetime": "2026-01-03T00:20:00+02:00"})

        captured = {}

        class Coordinator:
            horizon = 2
            directions = ("forward",)
            operations = None
            profile = SimpleNamespace(profile_id="p")

            def next_journeys(self, now, direction, **filters):
                captured.update(filters)
                return now.date(), ()

            def direction_status(self, day, direction):
                return "fresh"

            def search_status(self, start, stop, direction):
                captured["last_searched"] = stop
                return "fresh" if start == stop else "partial"

        response = _journey_response(Coordinator(), data, find=True)
        self.assertEqual(response["search_status"], "fresh")
        self.assertEqual(captured["last_searched"].isoformat(), response["date"])
        self.assertEqual(captured["arrive_by_datetime"], data["arrive_by_datetime"])

    def test_implicit_search_applies_deadlines_to_each_boarding_day(self):
        pytest.importorskip("homeassistant")
        from custom_components.ukrzaliznytsia.coordinator import ProfileCoordinator

        tomorrow = self.day + timedelta(days=1)
        departure = datetime.combine(tomorrow, time(8), UTC)
        arrival = datetime.combine(tomorrow, time(9), UTC)
        trip = self.trip(
            "tomorrow", StopTime("a", 1, None, departure), StopTime("c", 2, arrival, None)
        )
        coordinator = SimpleNamespace(
            horizon=2,
            journeys=lambda day, direction, operational=False, **filters: plan(
                [trip], self.profile, day=day, direction=direction, **filters
            ),
        )
        now = datetime.combine(self.day, time(7), UTC)
        search = ProfileCoordinator.next_journeys
        self.assertTrue(search(coordinator, now, "forward", arrive_by=time(9))[1])
        self.assertFalse(search(coordinator, now, "forward", arrive_by_datetime=now)[1])

    def test_legacy_deadline_is_not_invented_in_spring_gap(self):
        from zoneinfo import ZoneInfo

        tz = ZoneInfo("Europe/Kyiv")
        day = date(2026, 3, 29)
        depart = datetime.combine(day, time(1, 30), tz)
        arrive = datetime.combine(day, time(2, 30), tz)
        trip = self.trip("spring", StopTime("a", 1, None, depart), StopTime("c", 2, arrive, None))
        self.assertFalse(
            plan([trip], self.profile, day=day, direction="forward", arrive_by=time(3, 30))
        )
        self.assertTrue(
            plan([trip], self.profile, day=day, direction="forward", arrive_by_datetime=arrive)
        )

    def test_invalid_options(self):
        for kwargs in (
            {"direction": "bad"},
            {"direction": "forward", "sort": "bad"},
            {"direction": "forward", "walk_minutes": -1},
        ):
            with self.assertRaises(ValueError):
                plan([], self.profile, day=self.day, **kwargs)


if __name__ == "__main__":
    unittest.main()
