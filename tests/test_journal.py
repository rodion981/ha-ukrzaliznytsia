"""Test persistence and observation semantics without Home Assistant."""

import asyncio
import unittest
from copy import deepcopy

from custom_components.ukrzaliznytsia.journal import Journal

DAY = "2026-01-02"


def record(hour="08", stops=None):
    return {
        "number": "42",
        "departure": f"{DAY}T{hour}:00:00+02:00",
        "arrival": f"{DAY}T10:00:00+02:00",
        "stops": stops or ["a", "b"],
    }


class JournalTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.saved = []

        async def save(state):
            self.saved.append(deepcopy(state))

        self.save = save
        self.journal = Journal("profile", save, limit=3)

    async def observe(self, records, **kwargs):
        return await self.journal.observe(
            "forward", DAY, records, detected_at="2026-01-01T00:00:00+00:00", **kwargs
        )

    async def test_first_baseline_silent_and_restart(self):
        self.assertEqual(await self.observe({"one": record()}), ())
        self.assertEqual(len(self.saved), 1)
        self.journal = Journal("profile", self.save, state=self.saved[-1], limit=3)
        events = await self.observe({"one": record("09")})
        self.assertEqual(events[0]["event_type"], "departure_changed")
        self.assertEqual(events[0]["new_departure"], record("09")["departure"])
        self.assertEqual(await self.observe({"one": record("09")}), ())
        self.assertEqual(self.saved[-1], self.journal.to_dict())

    async def test_missing_twice_and_incomplete_does_not_change_pending(self):
        await self.observe({"one": record()})
        self.assertEqual(await self.observe({}), ())
        await self.observe({"one": record()}, complete=False)
        self.journal = Journal("profile", self.save, state=self.saved[-1], limit=3)
        events = await self.observe({})
        self.assertEqual(
            [x["event_type"] for x in events],
            ["removed", "first_changed", "last_changed", "frequency_changed"],
        )
        self.assertEqual(await self.observe({}), ())

    async def test_returned_train_resets_removal_confirmation(self):
        await self.observe({"one": record()})
        await self.observe({})
        await self.observe({"one": record()})
        self.assertEqual(await self.observe({}), ())

    async def test_scope_and_prune_on_incomplete(self):
        await self.observe({"one": record()})
        await self.journal.observe("reverse", DAY, {}, active_days=[DAY])
        await self.journal.observe(
            "forward", "2026-01-03", {}, complete=False, active_days=["2026-01-03"]
        )
        self.assertEqual(self.journal.to_dict()["snapshots"]["forward"], {})
        self.assertEqual(self.journal.to_dict()["snapshots"]["reverse"], {})
        self.assertEqual(await self.observe({"two": record()}), ())

    async def test_save_failure_rolls_back_baseline_pending_and_cursor(self):
        await self.observe({"one": record()})
        before = self.journal.to_dict()

        async def fail(_):
            raise OSError("storage failure")

        self.journal._save = fail
        with self.assertRaises(OSError):
            await self.observe({"one": record("09")})
        self.assertEqual(before, self.journal.to_dict())
        self.journal._save = self.save
        self.assertEqual((await self.observe({"one": record("09")}))[0]["cursor"], 1)

    async def test_cursor_bounded_paging_and_concurrent_updates(self):
        await self.observe({"one": record()})
        await asyncio.gather(
            self.observe({"one": record("09")}), self.observe({"one": record("07")})
        )
        events = self.journal.changes(after=0, limit=2)
        self.assertEqual(len(events), 2)
        self.assertGreater(events[0]["cursor"], 1)
        tail = self.journal.changes(after=events[-1]["cursor"])
        self.assertEqual(len(tail), 1)
        self.assertEqual(tail[0]["cursor"], self.journal.to_dict()["cursor"])

    async def test_added_arrival_stops_and_different_dates(self):
        await self.observe({})
        events = await self.observe({"one": record()})
        self.assertEqual(events[0]["event_type"], "added")
        updated = record(stops=["a", "x", "b"])
        updated["arrival"] = f"{DAY}T11:00:00+02:00"
        events = await self.observe({"one": updated})
        self.assertEqual([e["event_type"] for e in events], ["arrival_changed", "stops_changed"])
        self.assertEqual(await self.journal.observe("forward", "2026-01-03", {}), ())

    async def test_unknown_departure_does_not_create_false_aggregate(self):
        await self.observe({"one": {"number": "42"}})
        events = await self.observe({"one": record()})
        self.assertEqual(
            [event["event_type"] for event in events],
            ["departure_changed", "arrival_changed", "stops_changed"],
        )

    async def test_count_and_long_gap_are_scoped_to_visible_trains(self):
        await self.observe({"one": record(), "two": record("09")})
        events = await self.observe(
            {"one": record(), "two": record("10"), "three": {**record("11"), "visible_options": []}}
        )
        by_type = {item["event_type"]: item for item in events}
        self.assertEqual(by_type["gap_changed"]["new"]["minutes"], 120)
        self.assertNotIn("frequency_changed", by_type)

    async def test_station_times_and_recommendation_change_are_independent(self):
        initial = record()
        initial["options"] = [
            {
                "board": "88",
                "alight": "85",
                "departure": f"{DAY}T08:00:00+02:00",
                "arrival": f"{DAY}T08:20:00+02:00",
            },
            {
                "board": "88",
                "alight": "geo:375",
                "departure": f"{DAY}T08:00:00+02:00",
                "arrival": f"{DAY}T08:40:00+02:00",
            },
        ]
        initial["arrival"] = initial["options"][0]["arrival"]
        updated = deepcopy(initial)
        updated["arrival"] = initial["options"][1]["arrival"]  # recommendation moved
        updated["options"][1]["arrival"] = f"{DAY}T08:45:00+02:00"
        updated["arrival"] = updated["options"][1]["arrival"]
        await self.observe({"one": initial})
        events = await self.observe({"one": updated})
        changes = [e for e in events if e["event_type"] == "arrival_changed"]
        self.assertEqual(len(changes), 1)
        self.assertEqual(changes[0]["station_id"], "geo:375")
        self.assertEqual(changes[0]["previous"], f"{DAY}T08:40:00+02:00")
        self.assertEqual(changes[0]["new"], f"{DAY}T08:45:00+02:00")
        shifted = deepcopy(updated)
        shifted["arrival"] = shifted["options"][0]["arrival"]
        self.assertFalse(
            any(e["event_type"] == "arrival_changed" for e in await self.observe({"one": shifted}))
        )

    async def test_missing_requires_two_corroborated_observations(self):
        await self.observe({"one": record(), "two": record("09")})
        await self.observe({"two": record("09")})  # legacy pending is not corroborated
        events = await self.observe({"two": record("10")}, confirmed_missing={"one"})
        self.assertNotIn("removed", [e["event_type"] for e in events])
        self.assertIn("departure_changed", [e["event_type"] for e in events])
        await self.observe({"two": record("10")}, confirmed_missing=set())
        self.assertFalse(
            any(
                e["event_type"] == "removed"
                for e in await self.observe({"two": record("10")}, confirmed_missing={"one"})
            )
        )
        self.assertIn(
            "removed",
            [
                e["event_type"]
                for e in await self.observe({"two": record("10")}, confirmed_missing={"one"})
            ],
        )

    async def test_unfinished_scan_preserves_only_still_missing_confirmation(self):
        await self.observe({"one": record(), "two": record("09")})
        await self.observe({}, confirmed_missing={"one", "two"})
        await self.observe({"two": record("09")}, confirmed_missing=set(), preserve_missing=True)
        events = await self.observe({}, confirmed_missing={"one", "two"})
        removed = [e["train_number"] for e in events if e["event_type"] == "removed"]
        self.assertEqual(removed, ["42"])
        self.assertIn("two", self.journal.to_dict()["snapshots"]["forward"][DAY])

    async def test_repeated_station_sequences_are_compared_independently(self):
        initial = record()
        initial["options"] = [
            {"board": "88", "board_sequence": 1, "departure": f"{DAY}T08:00:00+02:00"},
            {"board": "88", "board_sequence": 3, "departure": f"{DAY}T09:00:00+02:00"},
        ]
        updated = deepcopy(initial)
        updated["options"][1]["departure"] = f"{DAY}T09:05:00+02:00"
        await self.observe({"one": initial})
        events = await self.observe({"one": updated})
        changes = [e for e in events if e["event_type"] == "departure_changed"]
        self.assertEqual(len(changes), 1)
        self.assertEqual((changes[0]["station_id"], changes[0]["station_sequence"]), ("88", 3))

    async def test_simultaneous_irpin_departure_and_both_arrivals(self):
        old = record()
        old["options"] = [
            {
                "board": "88",
                "alight": "85",
                "board_sequence": 1,
                "arrival_sequence": 2,
                "departure": f"{DAY}T08:00:00+02:00",
                "arrival": f"{DAY}T08:25:00+02:00",
            },
            {
                "board": "88",
                "alight": "2",
                "board_sequence": 1,
                "arrival_sequence": 3,
                "departure": f"{DAY}T08:00:00+02:00",
                "arrival": f"{DAY}T08:40:00+02:00",
            },
        ]
        new = deepcopy(old)
        for option, arrival in zip(new["options"], ("08:27", "08:44"), strict=True):
            option["departure"] = f"{DAY}T08:02:00+02:00"
            option["arrival"] = f"{DAY}T{arrival}:00+02:00"
            option["arrival_sequence"] += 1
        await self.observe({"6614": old})
        events = await self.observe({"6614": new})
        changes = [
            (e["event_type"], e["station_id"])
            for e in events
            if e["event_type"] in ("departure_changed", "arrival_changed")
        ]
        self.assertCountEqual(
            changes,
            [("departure_changed", "88"), ("arrival_changed", "85"), ("arrival_changed", "2")],
        )


if __name__ == "__main__":
    unittest.main()
