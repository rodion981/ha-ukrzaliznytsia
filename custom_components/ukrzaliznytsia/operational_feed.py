"""Shared independently scheduled UZ Vezemo feed."""

import asyncio
import logging
from datetime import UTC, datetime, timedelta
from time import monotonic

from aiohttp import ClientError, ClientTimeout, DummyCookieJar
from homeassistant.const import EVENT_HOMEASSISTANT_STOP
from homeassistant.core import callback
from homeassistant.helpers.aiohttp_client import async_create_clientsession
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .client import _retry_after
from .operations import VEZEMO_URL
from .source_parser import TimetableError
from .vezemo import VezemoSnapshot, parse_vezemo

_LOGGER = logging.getLogger(__name__)
_ACTIVE = timedelta(minutes=30)
_IDLE = timedelta(hours=1)
_MAX_BYTES = 2_000_000


class OperationalFeed(DataUpdateCoordinator[VezemoSnapshot]):
    """One request per installation and interval, independent of schedule polling."""

    def __init__(self, hass):
        super().__init__(
            hass,
            _LOGGER,
            config_entry=None,
            name="Ukrzaliznytsia operational feed",
            update_interval=_ACTIVE,
        )
        self._session = async_create_clientsession(
            hass, auto_cleanup=False, cookie_jar=DummyCookieJar()
        )
        hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STOP, self._detach)
        self._request_lock = asyncio.Lock()
        self._not_before = 0.0
        self._failures = 0
        self.last_success: datetime | None = None

    @callback
    def _detach(self, _event):
        self._session.detach()

    def _backoff(self, minimum: float = 0) -> None:
        self._failures += 1
        seconds = max(minimum, min(21600, 1800 * 2 ** min(self._failures - 1, 4)))
        self._not_before = monotonic() + seconds
        self.update_interval = timedelta(seconds=seconds)

    async def _async_update_data(self) -> VezemoSnapshot:
        async with self._request_lock:
            return await self._read_snapshot()

    async def _read_snapshot(self) -> VezemoSnapshot:
        remainder = self._not_before - monotonic()
        if 0 < remainder <= 2:
            # Home Assistant rounds timer scheduling down to the nearest second.
            await asyncio.sleep(remainder)
        if monotonic() < self._not_before:
            if self.last_update_success and self.data is not None:
                return self.data
            raise UpdateFailed("operational feed request is deferred")
        try:
            async with self._session.get(
                VEZEMO_URL,
                headers={
                    "User-Agent": "ha-ukrzaliznytsia/0.2 (+https://github.com/rodion981/ha-ukrzaliznytsia)"
                },
                timeout=ClientTimeout(total=15),
                allow_redirects=False,
            ) as response:
                if response.status != 200:
                    wait = 21600 if response.status in (401, 403) else 0
                    if response.status == 429:
                        wait = _retry_after(response.headers.get("Retry-After"))
                    self._backoff(wait)
                    raise UpdateFailed(f"operational feed returned HTTP {response.status}")
                content = bytearray()
                async for chunk in response.content.iter_chunked(65536):
                    content.extend(chunk)
                    if len(content) > _MAX_BYTES:
                        raise TimetableError("operational document exceeds the response limit")
            received = datetime.now(UTC)
            result = await asyncio.to_thread(parse_vezemo, content.decode("utf-8"), received)
        except (ClientError, TimeoutError, UnicodeError, TimetableError) as err:
            self._backoff()
            raise UpdateFailed("operational response is unavailable or invalid") from err
        self.last_success = received
        self._failures = 0
        self.update_interval = _ACTIVE if result.observations else _IDLE
        self._not_before = monotonic() + self.update_interval.total_seconds()
        return result
