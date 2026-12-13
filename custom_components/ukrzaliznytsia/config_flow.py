"""Profile configuration and options."""

from datetime import time

import voluptuous as vol
from homeassistant import config_entries
from homeassistant.helpers import selector

from . import get_client
from .client import expand_stations
from .const import DEFAULT_HORIZON, DEFAULT_INTERVAL, DOMAIN, EVENT_TYPES, MAX_HORIZON
from .source_parser import TimetableError


def _settings(defaults):
    return vol.Schema(
        {
            vol.Required("name", default=defaults.get("name", "")): vol.All(str, vol.Length(min=1)),
            vol.Required("walk_minutes", default=defaults.get("walk_minutes", 0)): vol.All(
                vol.Coerce(int), vol.Range(min=0, max=1440)
            ),
            vol.Required("buffer_minutes", default=defaults.get("buffer_minutes", 0)): vol.All(
                vol.Coerce(int), vol.Range(min=0, max=1440)
            ),
            vol.Required("reverse", default=defaults.get("reverse", True)): bool,
            vol.Optional(
                "board_primary", default=defaults.get("board_primary", "scheduled")
            ): selector.SelectSelector(
                selector.SelectSelectorConfig(
                    options=["scheduled", "reachable_first"], translation_key="board_primary"
                )
            ),
            vol.Optional(
                "operational_monitoring", default=defaults.get("operational_monitoring", False)
            ): bool,
            vol.Required("horizon", default=defaults.get("horizon", DEFAULT_HORIZON)): vol.All(
                vol.Coerce(int), vol.Range(min=1, max=MAX_HORIZON)
            ),
            vol.Required(
                "interval_minutes", default=defaults.get("interval_minutes", DEFAULT_INTERVAL)
            ): vol.All(vol.Coerce(int), vol.Range(min=360, max=1440)),
            vol.Optional("from_time", default=defaults.get("from_time", "")): str,
            vol.Optional("to_time", default=defaults.get("to_time", "")): str,
            vol.Required(
                "categories", default=defaults.get("categories", list(EVENT_TYPES))
            ): selector.SelectSelector(
                selector.SelectSelectorConfig(
                    options=list(EVENT_TYPES), multiple=True, translation_key="category"
                )
            ),
        }
    )


class _ProfileFlow:
    """Shared wizard for new and existing profiles."""

    def _defaults(self):
        return dict(self.config_entry.data) if getattr(self, "config_entry", None) else {}

    async def _search_terms(self, terms):
        words = [term.strip() for term in terms.split(",") if term.strip()]
        if not words or len(words) > 5:
            return {}
        client = get_client(self.hass)
        results = {}
        for word in dict.fromkeys(words):
            results.update(await client.search(word))
        return results

    async def _search(self, user_input=None):
        errors = {}
        if user_input is not None:
            try:
                self._origins = await self._search_terms(user_input["origin_search"])
                self._destinations = await self._search_terms(user_input["destination_search"])
                if not self._origins or not self._destinations:
                    errors["base"] = "no_stations"
                else:
                    return await self.async_step_stations()
            except TimetableError, OSError, TimeoutError:
                errors["base"] = "cannot_connect"
        return self.async_show_form(
            step_id="user" if isinstance(self, config_entries.ConfigFlow) else "station_search",
            data_schema=vol.Schema(
                {
                    vol.Required("origin_search"): vol.All(str, vol.Length(min=1)),
                    vol.Required("destination_search"): vol.All(str, vol.Length(min=1)),
                }
            ),
            errors=errors,
        )

    async def async_step_stations(self, user_input=None):
        defaults = self._defaults()
        errors = {}
        for key, options in (("origins", self._origins), ("destinations", self._destinations)):
            for value in defaults.get(key, []):
                options.setdefault(value, defaults.get("station_names", {}).get(value, value))
        if user_input is not None:
            if not user_input["origins"] or not user_input["destinations"]:
                errors["base"] = "no_stations"
            elif set(expand_stations(user_input["origins"])) & set(
                expand_stations(user_input["destinations"])
            ):
                errors["base"] = "overlapping_stations"
            else:
                self._selection = user_input
                return await self.async_step_settings()

        def station_selector(options):
            return selector.SelectSelector(
                selector.SelectSelectorConfig(
                    options=[
                        selector.SelectOptionDict(value=key, label=label)
                        for key, label in options.items()
                    ],
                    multiple=True,
                    mode=selector.SelectSelectorMode.DROPDOWN,
                )
            )

        return self.async_show_form(
            step_id="stations",
            errors=errors,
            data_schema=vol.Schema(
                {
                    vol.Required("origins", default=defaults.get("origins", [])): station_selector(
                        self._origins
                    ),
                    vol.Required(
                        "destinations", default=defaults.get("destinations", [])
                    ): station_selector(self._destinations),
                }
            ),
        )

    async def async_step_settings(self, user_input=None):
        errors = {}
        if user_input is not None:
            try:
                for key in ("from_time", "to_time"):
                    if user_input.get(key):
                        if time.fromisoformat(user_input[key]).tzinfo is not None:
                            raise ValueError("local time must not include timezone")
                    else:
                        user_input.pop(key, None)
                if not user_input["name"].strip():
                    raise ValueError("empty name")
            except ValueError:
                errors["base"] = "invalid_settings"
            else:
                data = {**self._defaults(), **self._selection, **user_input}
                for key in ("from_time", "to_time"):
                    if key not in user_input:
                        data.pop(key, None)
                data["name"] = data["name"].strip()
                ids = set(expand_stations(data["origins"])) | set(
                    expand_stations(data["destinations"])
                )
                data["station_walk_minutes"] = {
                    key: value
                    for key, value in data.get("station_walk_minutes", {}).items()
                    if key in ids
                }
                if hasattr(self, "_origins"):
                    names = {**data.get("station_names", {}), **self._origins, **self._destinations}
                    data["station_names"] = {
                        key: value
                        for key, value in names.items()
                        if key in ids or key in data["origins"] or key in data["destinations"]
                    }
                if "board_primary" not in user_input and "board_primary" not in data:
                    data["board_primary"] = (
                        "reachable_first"
                        if any(
                            len(expand_stations(data[key])) > 1
                            for key in ("origins", "destinations")
                        )
                        else "scheduled"
                    )
                return await self._finish(data)
        defaults = user_input or self._defaults()
        if "board_primary" not in defaults and getattr(self, "_selection", None):
            defaults["board_primary"] = (
                "reachable_first"
                if any(
                    len(expand_stations(self._selection[key])) > 1
                    for key in ("origins", "destinations")
                )
                else "scheduled"
            )
        return self.async_show_form(
            step_id="settings", data_schema=_settings(defaults), errors=errors
        )


class UkrzaliznytsiaConfigFlow(_ProfileFlow, config_entries.ConfigFlow, domain=DOMAIN):
    VERSION = 1

    async def async_step_user(self, user_input=None):
        return await self._search(user_input)

    async def _finish(self, data):
        return self.async_create_entry(title=data["name"], data=data)

    @staticmethod
    def async_get_options_flow(config_entry):
        return UkrzaliznytsiaOptionsFlow()


class UkrzaliznytsiaOptionsFlow(_ProfileFlow, config_entries.OptionsFlow):
    async def async_step_init(self, user_input=None):
        return self.async_show_menu(
            step_id="init", menu_options=["preferences", "station_search", "station_walk"]
        )

    async def async_step_preferences(self, user_input=None):
        defaults = self._defaults()
        self._selection = {key: defaults[key] for key in ("origins", "destinations")}
        return await self.async_step_settings(user_input)

    async def async_step_station_search(self, user_input=None):
        return await self._search(user_input)

    def _station_names(self, data):
        names = dict(data.get("station_names", {}))
        runtime = getattr(self.config_entry, "runtime_data", None)
        if runtime:
            for cache in (runtime.cached, runtime.partial):
                for trips in cache.values():
                    for trip in trips:
                        for stop in trip.stops:
                            if (
                                stop.station_name
                                and names.get(stop.station_id, stop.station_id) == stop.station_id
                            ):
                                names[stop.station_id] = stop.station_name
        return names

    async def async_step_station_walk(self, user_input=None):
        data = self._defaults()
        stations = tuple(
            dict.fromkeys(
                (*expand_stations(data["origins"]), *expand_stations(data["destinations"]))
            )
        )
        if user_input is not None:
            if user_input["station"] in stations:
                self._walk_station = user_input["station"]
                return await self.async_step_station_walk_edit()
        names = self._station_names(data)
        return self.async_show_form(
            step_id="station_walk",
            data_schema=vol.Schema(
                {
                    vol.Required("station"): selector.SelectSelector(
                        selector.SelectSelectorConfig(
                            options=[
                                selector.SelectOptionDict(
                                    value=station,
                                    label=f"{names.get(station, station)} ({station})"
                                    if names.get(station, station) != station
                                    else station,
                                )
                                for station in stations
                            ],
                            mode=selector.SelectSelectorMode.DROPDOWN,
                        )
                    )
                }
            ),
        )

    async def async_step_station_walk_edit(self, user_input=None):
        data = self._defaults()
        station = self._walk_station
        walks = dict(data.get("station_walk_minutes", {}))
        errors = {}
        if user_input is not None:
            value = user_input.get("minutes")
            if not user_input.get("use_default") and (
                type(value) is not int or not 0 <= value <= 1440
            ):
                errors["base"] = "invalid_walk_minutes"
            else:
                if user_input.get("use_default"):
                    walks.pop(station, None)
                else:
                    walks[station] = value
                data["station_walk_minutes"] = walks
                return await self._finish(data)
        walk = walks.get(station, data.get("walk_minutes", 0))
        buffer = data.get("buffer_minutes", 0)
        return self.async_show_form(
            step_id="station_walk_edit",
            errors=errors,
            description_placeholders={
                "station": self._station_names(data).get(station, station),
                "station_id": station,
                "walk": str(walk),
                "buffer": str(buffer),
                "total": str(walk + buffer),
            },
            data_schema=vol.Schema(
                {
                    vol.Required("use_default", default=station not in walks): bool,
                    vol.Required("minutes", default=walk): vol.All(int, vol.Range(min=0, max=1440)),
                }
            ),
        )

    async def _finish(self, data):
        self.hass.config_entries.async_update_entry(
            self.config_entry, title=data["name"], data=data
        )
        return self.async_create_entry(data={})
