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
                options.setdefault(value, value)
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
                return await self._finish(data)
        return self.async_show_form(
            step_id="settings", data_schema=_settings(user_input or self._defaults()), errors=errors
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
        return self.async_show_menu(step_id="init", menu_options=["preferences", "station_search"])

    async def async_step_preferences(self, user_input=None):
        defaults = self._defaults()
        self._selection = {key: defaults[key] for key in ("origins", "destinations")}
        return await self.async_step_settings(user_input)

    async def async_step_station_search(self, user_input=None):
        return await self._search(user_input)

    async def _finish(self, data):
        self.hass.config_entries.async_update_entry(
            self.config_entry, title=data["name"], data=data
        )
        return self.async_create_entry(data={})
