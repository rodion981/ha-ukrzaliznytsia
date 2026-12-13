import asyncio

from custom_components.ukrzaliznytsia.config_flow import UkrzaliznytsiaOptionsFlow, _ProfileFlow


class FakeFlow:
    config_entry = None
    _station_names = UkrzaliznytsiaOptionsFlow._station_names
    async_step_settings = _ProfileFlow.async_step_settings
    async_step_station_walk = UkrzaliznytsiaOptionsFlow.async_step_station_walk
    async_step_station_walk_edit = UkrzaliznytsiaOptionsFlow.async_step_station_walk_edit

    def __init__(self):
        self.data = {
            "name": "Test",
            "origins": ["geo:375"],
            "destinations": ["85"],
            "walk_minutes": 15,
            "buffer_minutes": 3,
            "station_walk_minutes": {"1": 0, "85": 8, "old": 9},
            "station_names": {"1": "Platform 1", "85": "Destination"},
        }
        self._selection = {key: self.data[key] for key in ("origins", "destinations")}

    def _defaults(self):
        return dict(self.data)

    def async_show_form(self, **kwargs):
        return kwargs

    async def _finish(self, data):
        self.data = data
        return data


def test_station_walk_both_groups_zero_and_reset():
    async def run():
        flow = FakeFlow()
        form = await flow.async_step_station_walk()
        assert form["data_schema"]({"station": "2"})["station"] == "2"
        assert form["data_schema"]({"station": "85"})["station"] == "85"
        form = await flow.async_step_station_walk({"station": "1"})
        assert form["description_placeholders"]["total"] == "3"
        await flow.async_step_station_walk_edit({"use_default": True, "minutes": 0})
        assert "1" not in flow.data["station_walk_minutes"]
        await flow.async_step_station_walk({"station": "85"})
        await flow.async_step_station_walk_edit({"use_default": False, "minutes": 0})
        assert flow.data["station_walk_minutes"]["85"] == 0

    asyncio.run(run())


def test_settings_prunes_removed_and_recommends_multi():
    async def run():
        flow = FakeFlow()
        result = await flow.async_step_settings({"name": "Test"})
        assert result["station_walk_minutes"] == {"1": 0, "85": 8}
        assert result["board_primary"] == "reachable_first"

    asyncio.run(run())
