"""Isolated Core, real adaptive cache and options flow with deterministic source fixtures."""

import asyncio
import shutil
from datetime import datetime, time, timedelta
from pathlib import Path
from types import MappingProxyType
from unittest.mock import AsyncMock, Mock, patch

import yaml
from homeassistant import loader
from homeassistant.bootstrap import async_load_base_functionality
from homeassistant.config_entries import ConfigEntries, ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.template import Template

from custom_components.ukrzaliznytsia.client import TimetableClient
from custom_components.ukrzaliznytsia.const import DOMAIN
from custom_components.ukrzaliznytsia.source_parser import KYIV, BoardRow, Call, Train
from custom_components.ukrzaliznytsia.vezemo import VezemoSnapshot


def test_personal_and_large_profile(tmp_path):
    source = Path(__file__).resolve().parents[1] / "custom_components" / DOMAIN
    shutil.copytree(source, tmp_path / "custom_components" / DOMAIN)
    asyncio.run(exercise(tmp_path))


async def exercise(tmp_path):
    now = datetime.now(KYIV)
    today = now.date()
    tomorrow = today + timedelta(days=1)
    hass = HomeAssistant(str(tmp_path))
    hass.config.skip_pip = True
    loader.async_setup(hass)
    hass.config_entries = ConfigEntries(hass, {})
    client = TimetableClient(Mock())
    client._fetch = AsyncMock(return_value="fixture")
    feed = Mock(data=VezemoSnapshot(now, now, ()), last_success=now, last_update_success=True)
    hass.data[DOMAIN] = {"client": client, "operational_feed": feed}

    def board(body, sid, day):
        return tuple(
            BoardRow(
                str(i),
                str(6000 + i),
                time(9) if sid == "88" else None,
                None if sid == "88" else time(8),
                today,
                today + timedelta(days=31),
                "daily",
            )
            for i in ([99] if sid == "88" else range(1, 73))
        )

    def train(body, tid):
        stops = (
            (
                Call(1, "2", None, time(8), "Київ-Пас. (Приміський)"),
                Call(2, "85", time(8, 19), time(8, 20), "Святошин"),
                Call(3, "88", time(9), None, "Ірпінь"),
            )
            if tid == "99"
            else (
                Call(1, "1", None, time(8), "Київ-Пас. (Північна)"),
                Call(2, "82", time(11), None, "Гребінка"),
            )
        )
        return Train(tid, str(6000 + int(tid)), stops)

    async def add(name, start, end):
        entry = ConfigEntry(
            domain=DOMAIN,
            title=name,
            data={
                "name": name,
                "origins": [start],
                "destinations": end,
                "horizon": 3,
                "operational_monitoring": True,
                "buffer_minutes": 3,
                "walk_minutes": 15,
            },
            options={},
            source="user",
            discovery_keys=MappingProxyType({}),
            minor_version=1,
            subentries_data=None,
            unique_id=None,
            version=1,
        )
        await hass.config_entries.async_add(entry)
        await hass.async_block_till_done(wait_background_tasks=True)
        return entry

    try:
        assert await async_load_base_functionality(hass)
        with (
            patch("custom_components.ukrzaliznytsia.client.parse_board", board),
            patch("custom_components.ukrzaliznytsia.client.parse_train", train),
            patch("custom_components.ukrzaliznytsia.client.parse_direct", return_value=()),
        ):
            entry = await add("Ірпінь ↔ Київ", "88", ["85", "geo:375"])
            big = await add("Київ ↔ Гребінка", "1", ["82"])
            c = entry.runtime_data
            b = big.runtime_data
            assert c.operations.feed is b.operations.feed is feed
            for _ in range(5):
                if len(b.cached.get(tomorrow, ())) == 72:
                    break
                await b.async_refresh()
            assert len({t.instance_id for t in b.cached[tomorrow]}) == len(b.cached[tomorrow]) == 72
            await hass.async_block_till_done(wait_background_tasks=True)

            def snapshot():
                return (
                    client._fetch.await_count,
                    set(er.async_get(hass).entities),
                    dict(c.cached),
                    c.journal.to_dict(),
                    list(c.operations.journal),
                )

            before = snapshot()
            opts = hass.config_entries.options
            form = await opts.async_init(entry.entry_id)
            fid = form["flow_id"]
            form = await opts.async_configure(fid, {"next_step_id": "preferences"})
            settings = form["data_schema"]({})
            settings["walk_minutes"] = 12
            await opts.async_configure(fid, settings)
            await hass.async_block_till_done(wait_background_tasks=True)
            assert entry.runtime_data is c and c.profile.walk_minutes == 12
            walks = {"88": 17, "85": 11, "1": 23, "2": 18}
            for station, minutes in walks.items():
                form = await opts.async_init(entry.entry_id)
                fid = form["flow_id"]
                await opts.async_configure(fid, {"next_step_id": "station_walk"})
                await opts.async_configure(fid, {"station": station})
                result = await opts.async_configure(fid, {"minutes": minutes, "use_default": False})
                assert result["type"] == "create_entry"
                await hass.async_block_till_done(wait_background_tasks=True)
            assert entry.runtime_data is c and c.profile.station_walk_minutes == walks
            for mode in ("next_scheduled", "next_reachable", "earliest_arrival"):
                data = {
                    "profile_id": entry.entry_id,
                    "direction": "reverse",
                    "date": tomorrow.isoformat(),
                    "mode": mode,
                    "include_boarding_options": True,
                }
                reply = await hass.services.async_call(
                    DOMAIN,
                    "get_departures" if mode == "next_scheduled" else "find_journeys",
                    data,
                    blocking=True,
                    return_response=True,
                )
                (row,) = reply["journeys"]
                assert [o["walking_time"] for o in row["boarding_options"]] == [21, 14]
            generator = Path(__file__).resolve().parents[1] / "examples/journeys.jinja"
            rendered = Template(generator.read_text(encoding="utf-8"), hass).async_render()
            actions = [a for a in yaml.safe_load_all(rendered) if a]
            assert len(actions) == 20
            assert {a["data"]["profile_id"] for a in actions} == {entry.entry_id, big.entry_id}
            for action in actions:
                await hass.services.async_call(
                    DOMAIN,
                    action["action"].split(".")[1],
                    action["data"],
                    blocking=True,
                    return_response=True,
                )
            assert snapshot() == before
    finally:
        await hass.async_stop(force=True)
