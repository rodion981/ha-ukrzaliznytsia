"""Exercise normal config flow, update, action, and event paths on real HA Core."""

import asyncio
import json
import shutil
from datetime import datetime, time, timedelta
from pathlib import Path
from types import MappingProxyType
from unittest.mock import AsyncMock, Mock, patch

import pytest

from custom_components.ukrzaliznytsia.client import Schedule
from custom_components.ukrzaliznytsia.const import DOMAIN, EVENT_TYPES
from custom_components.ukrzaliznytsia.model import StopTime, Trip
from custom_components.ukrzaliznytsia.source_parser import KYIV
from custom_components.ukrzaliznytsia.vezemo import VezemoObservation, VezemoSnapshot


def test_home_assistant_profile_and_durable_changes(tmp_path):
    pytest.importorskip("homeassistant")
    from homeassistant import loader
    from homeassistant.bootstrap import async_load_base_functionality
    from homeassistant.config_entries import ConfigEntries, ConfigEntry, ConfigEntryState
    from homeassistant.core import HomeAssistant
    from homeassistant.helpers import entity_registry as er
    from homeassistant.helpers import translation
    from homeassistant.util.file import WriteError

    source = Path(__file__).resolve().parents[1] / "custom_components" / DOMAIN
    shutil.copytree(source, tmp_path / "custom_components" / DOMAIN)

    class FixtureClient:
        departure = time(11, 32)
        unavailable = False
        omitted = False
        contradicts = False
        preview_second = True

        def __init__(self):
            self.requested = []
            self.proofs = []

        async def search(self, term):
            return {
                "Ірпінь": {"88": "Ірпінь"},
                "Святошин": {"85": "Святошин"},
                "Київ-Пасажирський": {"geo:375": "Київ-Пасажирський"},
            }[term]

        async def schedule(self, _profile, day):
            self.requested.append(day)
            if self.unavailable:
                return Schedule((), False, ("station_board_unverified",))
            if self.omitted:
                return Schedule((), True)
            boarding = datetime.combine(day, self.departure, KYIV)
            s = datetime.combine(day, time(11, 47), KYIV)
            kyiv = datetime.combine(day, time(12, 17), KYIV)
            trip = Trip(
                f"fixture:{day}",
                "1",
                "6614",
                day,
                (
                    StopTime("88", 1, None, boarding, station_name="Ірпінь"),
                    StopTime("85", 2, s, s, station_name="Святошин"),
                    StopTime("2", 3, kyiv, None, station_name="Київ-Пас. (Приміський)"),
                ),
            )
            previous = day - timedelta(days=1)
            late = Trip(
                f"night:{previous}",
                "2",
                "6601",
                previous,
                (
                    StopTime("2", 1, None, datetime.combine(previous, time(23, 55), KYIV)),
                    StopTime("88", 2, datetime.combine(day, time(0, 9), KYIV), None),
                ),
            )
            complete = not (_profile.name == "Second profile" and self.preview_second)
            return Schedule((trip, late), complete)

        async def corroborate_removals(self, _profile, _day, _direction, _ids, progress, **_kwargs):
            self.proofs.append(_direction)
            progress["checked"] = progress.get("checked", 0) + 1
            return set() if self.contradicts else None

    async def exercise():
        hass = HomeAssistant(str(tmp_path))
        hass.config.skip_pip = True
        loader.async_setup(hass)
        hass.config_entries = ConfigEntries(hass, {})
        client = FixtureClient()
        hass.data[DOMAIN] = {"client": client}
        try:
            assert await async_load_base_functionality(hass)
            flow = hass.config_entries.flow
            result = await flow.async_init(DOMAIN, context={"source": "user"})
            flow_id = result["flow_id"]
            assert result["step_id"] == "user"
            result = await flow.async_configure(
                flow_id,
                {
                    "origin_search": "Ірпінь",
                    "destination_search": "Святошин, Київ-Пасажирський",
                },
            )
            assert result["step_id"] == "stations"
            result = await flow.async_configure(
                flow_id,
                {
                    "origins": ["88"],
                    "destinations": ["85", "geo:375"],
                },
            )
            assert result["step_id"] == "settings"
            result = await flow.async_configure(
                flow_id,
                {
                    "name": "Пілот",
                    "reverse": True,
                    "horizon": 1,
                    "interval_minutes": 360,
                    "walk_minutes": 15,
                    "buffer_minutes": 0,
                    "categories": list(EVENT_TYPES),
                },
            )
            assert result["type"] == "create_entry"
            await hass.async_block_till_done(wait_background_tasks=True)
            (entry,) = hass.config_entries.async_entries(DOMAIN)
            assert entry.state is ConfigEntryState.LOADED
            coordinator = entry.runtime_data
            assert coordinator.profile.destinations == ("85", "1", "2")
            assert coordinator.journal.changes() == ()
            registry = er.async_get(hass)
            requested = client.requested.copy()
            board_ids = {}
            for direction in ("forward", "reverse"):
                board_id = registry.async_get_entity_id(
                    "sensor", DOMAIN, f"{entry.entry_id}_{direction}_departures"
                )
                board_ids[direction] = board_id
                board = hass.states.get(board_id)
                assert board.attributes["icon"] == "mdi:timetable"
                assert board.attributes["schedule_status"] == "fresh"
                assert isinstance(board.attributes["departures"], list)
                json.dumps(dict(board.attributes))
            assert client.requested == requested
            count_id = registry.async_get_entity_id(
                "sensor", DOMAIN, f"{entry.entry_id}_forward_count_today"
            )
            assert "unit_of_measurement" not in hass.states.get(count_id).attributes
            ukrainian = await translation.async_get_translations(hass, "uk", "entity", [DOMAIN])
            english = await translation.async_get_translations(hass, "en", "entity", [DOMAIN])
            count_name = f"component.{DOMAIN}.entity.sensor.count_today_forward.name"
            assert ukrainian[count_name].startswith("Рейсів сьогодні")
            assert english[count_name].startswith("Trains today")

            async def call(action, **fields):
                return await hass.services.async_call(
                    DOMAIN,
                    action,
                    {"profile_id": entry.entry_id, **fields},
                    blocking=True,
                    return_response=True,
                )

            response = await call("get_departures")
            assert response["total"] == 1
            assert len(response["journeys"][0]["journeys"]) == 2
            assert response["journeys"][0]["delay_minutes"] is None
            json.dumps(response)
            reverse = await call("get_departures", direction="reverse", mode="last")
            assert reverse["schedule_status"] == "fresh"
            leg = reverse["journeys"][0]["recommended"]
            assert datetime.fromisoformat(leg["departure"]).time() == time(23, 55)
            assert datetime.fromisoformat(leg["arrival"]).date() == datetime.now(
                KYIV
            ).date() + timedelta(days=1)
            client.departure = time(11, 34)
            with patch(
                "homeassistant.helpers.storage.write_utf8_file_atomic",
                side_effect=WriteError("disk"),
            ):
                await coordinator.async_refresh()
            assert not coordinator.journal.changes()
            assert (await call("get_departures"))["journeys"] == response["journeys"]
            client.departure = time(11, 33)
            await coordinator.async_refresh()
            await hass.async_block_till_done()
            changes = await call("get_schedule_changes", types=["departure_changed"])
            assert len(changes["changes"]) == 1
            assert datetime.fromisoformat(changes["changes"][0]["new_departure"]).time() == time(
                11, 33
            )
            assert any(
                state.attributes.get("change_id") for state in hass.states.async_all("event")
            )
            assert await hass.config_entries.async_reload(entry.entry_id)
            await hass.async_block_till_done(wait_background_tasks=True)
            assert (await call("get_schedule_changes", types=["departure_changed"]))[
                "changes"
            ] == changes["changes"]
            client.omitted = True
            await entry.runtime_data.async_refresh()
            held = await call("get_departures")
            assert held["schedule_status"] == "partial" and held["total"] == 0
            assert await hass.config_entries.async_reload(entry.entry_id)
            await hass.async_block_till_done(wait_background_tasks=True)
            assert max(p["checked"] for p in entry.runtime_data.removal_progress.values()) >= 2
            assert (await call("get_departures"))["schedule_status"] == "partial"
            for key, proof in entry.runtime_data.removal_progress.items():
                proof["last_attempt"] = 1 if key.endswith(":forward") else 0
            client.proofs.clear()
            client.contradicts = True
            await entry.runtime_data.async_refresh()
            assert client.proofs[:2] == ["reverse", "forward"]
            contradicted = await call("get_departures")
            assert contradicted["schedule_status"] == "partial" and contradicted["total"] == 1
            client.omitted = False
            await entry.runtime_data.async_refresh()
            client.unavailable = True
            await entry.runtime_data.async_refresh()
            assert (await call("get_departures"))["schedule_status"] == "stale"
            assert (await call("get_schedule_changes", cursor=changes["next_cursor"]))[
                "changes"
            ] == []
            opts = hass.config_entries.options
            form = await opts.async_init(entry.entry_id)
            assert form["type"] == "menu"
            form = await opts.async_configure(form["flow_id"], {"next_step_id": "preferences"})
            assert form["step_id"] == "settings"
            result = await opts.async_configure(
                form["flow_id"],
                {
                    "name": "Пілот 2",
                    "walk_minutes": 20,
                    "buffer_minutes": 0,
                    "reverse": True,
                    "horizon": 1,
                    "interval_minutes": 360,
                    "categories": list(EVENT_TYPES),
                },
            )
            assert result["type"] == "create_entry"
            await hass.async_block_till_done(wait_background_tasks=True)
            assert entry.runtime_data.profile.walk_minutes == 20
            assert entry.runtime_data.profile.name == "Пілот 2"
            assert (
                registry.async_get_entity_id(
                    "sensor", DOMAIN, f"{entry.entry_id}_forward_count_today"
                )
                == count_id
            )
            for direction, board_id in board_ids.items():
                assert (
                    registry.async_get_entity_id(
                        "sensor", DOMAIN, f"{entry.entry_id}_{direction}_departures"
                    )
                    == board_id
                )
            assert (await call("get_schedule_changes", types=["departure_changed"]))[
                "changes"
            ] == changes["changes"]
            client.unavailable = False
            active = entry.runtime_data
            active.horizon = 10
            today = datetime.now(KYIV).date()
            client.requested.clear()
            await active.async_refresh()
            assert client.requested == [today + timedelta(days=n) for n in range(7)]
            client.requested.clear()
            await active.async_refresh()
            assert client.requested == [today + timedelta(days=n) for n in (0, 1, 2, 3, 7, 8, 9)]
            assert active.direction_status(today + timedelta(days=8), "reverse") == "fresh"
            # An existing v0.1.2 entry loads without an operational setting, then opts in.
            legacy = {
                key: value for key, value in entry.data.items() if key != "operational_monitoring"
            }
            hass.config_entries.async_update_entry(entry, data=legacy)
            await hass.async_block_till_done(wait_background_tasks=True)
            assert entry.runtime_data.operations is None
            feed_time = datetime.combine(today, time(1), KYIV)
            future = today + timedelta(days=1)
            simulated = Mock(
                data=VezemoSnapshot(
                    feed_time,
                    feed_time,
                    (
                        VezemoObservation(
                            "6614", future, "Ірпінь", "Київ-Пас. (Приміський)", "cancelled"
                        ),
                    ),
                ),
                last_update_success=True,
                last_success=feed_time,
            )
            hass.data[DOMAIN]["operational_feed"] = simulated
            existing_changes = (await call("get_schedule_changes"))["changes"]
            hass.config_entries.async_update_entry(
                entry, data={**legacy, "operational_monitoring": True, "horizon": 3}
            )
            await hass.async_block_till_done(wait_background_tasks=True)
            active = entry.runtime_data
            assert active.operations is not None
            assert (await call("get_operational_changes"))["changes"] == []
            assert (await call("get_schedule_changes"))["changes"] == existing_changes
            planned = await call("get_departures", date=future.isoformat())
            assert planned["total"] == 1
            assert planned["journeys"][0]["operational_status"] == "cancelled"
            assert (await call("find_journeys", date=future.isoformat()))["total"] == 0
            board = hass.states.get(board_ids["forward"])
            assert any(item.get("cancelled") for item in board.attributes["departures"])
            second = ConfigEntry(
                domain=DOMAIN,
                title="Second profile",
                data={**entry.data, "name": "Second profile"},
                options={},
                source="user",
                discovery_keys=MappingProxyType({}),
                minor_version=1,
                subentries_data=None,
                unique_id=None,
                version=1,
            )
            await hass.config_entries.async_add(second)
            await hass.async_block_till_done(wait_background_tasks=True)
            assert second.runtime_data.operations.feed is active.operations.feed
            diagnostic = await hass.services.async_call(
                DOMAIN,
                "get_operational_diagnostics",
                {"profile_id": second.entry_id, "train_number": "6614"},
                blocking=True,
                return_response=True,
            )
            assert diagnostic["match_state"] == "matched"
            assert diagnostic["relevant_rejections"] == [
                {"train_number": "6614", "reasons": {"cancellation_requires_complete_schedule": 1}}
            ]
            assert diagnostic["train_reasons"] == {"cancellation_requires_complete_schedule": 1}
            assert diagnostic["candidate_rejections"][0]["source_trip_id"] == "1"
            assert diagnostic["candidate_rejections"][0]["schedule_status"] == "partial"
            summary = await hass.services.async_call(
                DOMAIN,
                "get_operational_diagnostics",
                {"profile_id": second.entry_id},
                blocking=True,
                return_response=True,
            )
            assert summary["relevant_rejections"] == diagnostic["relevant_rejections"]
            assert summary["route_mismatch_samples"] == []
            assert "relevant_rejections" not in second.runtime_data.operations.diagnostics(
                datetime.now(KYIV)
            )
            client.preview_second = False
            await second.runtime_data.async_refresh()
            await hass.async_block_till_done(wait_background_tasks=True)
            assert second.runtime_data.operations.cancellations(
                second.runtime_data.cached[future], datetime.now(KYIV)
            )
            assert not second.runtime_data.operations.journal
            assert not simulated.async_request_refresh.called
            await hass.config_entries.async_remove(second.entry_id)
            assert (
                registry.async_get_entity_id(
                    "sensor", DOMAIN, f"{entry.entry_id}_forward_count_today"
                )
                == count_id
            )
            path = tmp_path / ".storage" / f"{DOMAIN}.{entry.entry_id}"
            assert path.is_file()
            io = active.store._io
            write = type(io).async_write
            started, release = asyncio.Event(), asyncio.Event()

            async def paused(store_io, *args):
                if store_io is io:
                    started.set()
                    await release.wait()
                await write(store_io, *args)

            with patch.object(type(io), "async_write", new=paused):
                refresh = asyncio.create_task(active.async_refresh())
                await asyncio.wait_for(started.wait(), timeout=5)
                removal = asyncio.create_task(hass.config_entries.async_remove(entry.entry_id))
                try:
                    async with asyncio.timeout(5):
                        while not active._suspended:
                            await asyncio.sleep(0)
                    assert not removal.done()
                finally:
                    release.set()
                await asyncio.gather(refresh, removal)
            assert not path.exists()
            assert not hass.config_entries.async_entries(DOMAIN)
            # Two isolated Core entries with the real adaptive client and HA Stores.
            from custom_components.ukrzaliznytsia import get_client
            from custom_components.ukrzaliznytsia.source_parser import BoardRow, Call, Train

            hass.data[DOMAIN].pop("client")
            with patch(
                "homeassistant.helpers.aiohttp_client.async_get_clientsession", return_value=Mock()
            ):
                shared = get_client(hass)
            shared._fetch = AsyncMock(return_value="body")

            def fixture_board(_body, sid, day):
                return (
                    BoardRow(
                        "11", "6614", None, time(8), today, today + timedelta(days=31), "daily"
                    ),
                )

            route = Train(
                "11", "6614", (Call(1, "88", None, time(8)), Call(2, "85", time(9), None))
            )
            ids = []
            with (
                patch("custom_components.ukrzaliznytsia.client.parse_board", fixture_board),
                patch("custom_components.ukrzaliznytsia.client.parse_train", return_value=route),
            ):
                for name in ("adaptive A", "adaptive B"):
                    item = ConfigEntry(
                        domain=DOMAIN,
                        title=name,
                        data={"origins": ["88"], "destinations": ["85"], "horizon": 3},
                        options={},
                        source="user",
                        discovery_keys=MappingProxyType({}),
                        minor_version=1,
                        subentries_data=None,
                        unique_id=None,
                        version=1,
                    )
                    await hass.config_entries.async_add(item)
                    ids.append(item.entry_id)
                await hass.async_block_till_done(wait_background_tasks=True)
                assert shared._fetch.await_count == 5
                for pid in ids:

                    async def inspect(details):
                        return await hass.services.async_call(
                            DOMAIN,
                            "get_schedule_diagnostics",
                            {
                                "profile_id": pid,
                                "date": today.isoformat(),
                                "include_candidates": details,
                            },
                            blocking=True,
                            return_response=True,
                        )

                    info = await inspect(False)
                    assert len(info["days"]) == 2 and len(info["anchors"]) == 2
                    assert info["days"][0]["materialized"] == 1
                    assert "candidates" not in info["anchors"][today.isoformat()]
                    assert (await inspect(True))["anchors"][today.isoformat()]["candidates"][0][
                        "number"
                    ] == "6614"
                    await hass.config_entries.async_remove(pid)
                assert shared._fetch.await_count == 5
        finally:
            await hass.async_stop(force=True)

    asyncio.run(exercise())


def test_same_number_instance_keeps_its_journal_key():
    from custom_components.ukrzaliznytsia.coordinator import _record_keys

    now = datetime.now(KYIV).date()
    known = Trip("known", "101", "6601", now, ())
    extra = Trip("extra", "102", "6601", now, ())
    old = {"6601": {"number": "6601", "source_trip_id": "101"}}
    keys = _record_keys([extra, known], old)
    assert keys == ["6601:extra", "6601"]
    with_extra = {
        **old,
        keys[0]: {"number": "6601", "source_trip_id": "102", "instance_id": "extra"},
    }
    assert _record_keys([known], with_extra) == ["6601"]


def test_freshness_updates_after_kyiv_midnight():
    from custom_components.ukrzaliznytsia import entity, sensor

    before = datetime(2026, 12, 14, 23, 59, tzinfo=KYIV)
    after = before + timedelta(minutes=1)

    async def exercise():
        coordinator = Mock()
        coordinator.data = {before.date(): "fresh", after.date(): "partial"}
        item = sensor.TimetableSensor(coordinator, sensor._PROFILE[0])
        item.hass = Mock()
        with (
            patch.object(entity.CoordinatorEntity, "async_added_to_hass", AsyncMock()),
            patch.object(entity, "async_track_time_interval") as registration,
            patch.object(sensor, "datetime") as clock,
            patch.object(item, "async_write_ha_state") as write,
        ):
            await item.async_added_to_hass()
            clock.now.return_value = before
            assert item.native_value == "fresh"
            clock.now.return_value = after
            registration.call_args.args[1](after)
            write.assert_called_once()
            assert item.native_value == "partial"

    asyncio.run(exercise())
