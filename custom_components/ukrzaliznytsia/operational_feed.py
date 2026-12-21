"""Shared independently scheduled UZ Vezemo feed."""

import asyncio
import logging
from datetime import UTC, datetime, timedelta
from math import ceil
from time import monotonic

from aiohttp import ClientError, ClientTimeout, DummyCookieJar
from homeassistant.const import EVENT_HOMEASSISTANT_STOP
from homeassistant.core import callback
from homeassistant.helpers.aiohttp_client import async_create_clientsession
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .client import _retry_after
from .operations import FORECAST_TTL, VEZEMO_URL
from .source_parser import TimetableError
from .vezemo import VezemoSnapshot, parse_vezemo

_LOGGER = logging.getLogger(__name__)
_ACTIVE = timedelta(minutes=30)
_IDLE = timedelta(hours=1)
_MIN_ACTIVE = timedelta(minutes=15)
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
        self.last_attempt: datetime | None = None
        self.last_error: str | None = None
        self.next_retry_at: datetime | None = None
        self.last_http_status: int | None = None
        self.response_size_bytes: int | None = None
        self.response_size_complete = False
        self.fetch_state = "idle"
        self.poll_reason = "initial"
        self._last_publication: datetime | None = None

    @callback
    def _detach(self, _event):
        self._session.detach()

    def _failure(self, reason: str, *, minimum: float = 0) -> UpdateFailed:
        self._failures += 1
        now = datetime.now(UTC)
        maximum = (datetime.max.replace(tzinfo=UTC) - now).days * 86400
        seconds = min(maximum, max(minimum, min(21600, 1800 * 2 ** min(self._failures - 1, 4))))
        self._not_before = monotonic() + seconds
        self.next_retry_at = now + timedelta(seconds=seconds)
        self.update_interval = timedelta(seconds=seconds)
        self.last_error = reason
        self.fetch_state = "failed"
        self.poll_reason = "backoff"
        # HA logs the first failure and recovery itself. Log new HTTP attempts during an outage too.
        if not self.last_update_success:
            _LOGGER.warning("Operational feed attempt failed: %s", reason)
        return UpdateFailed(reason, retry_after=ceil(seconds))

    def request_diagnostics(self) -> dict:
        return {
            "last_error": self.last_error,
            "consecutive_failures": self._failures,
            "next_retry_at": self.next_retry_at.isoformat() if self.next_retry_at else None,
            "last_attempt": self.last_attempt.isoformat() if self.last_attempt else None,
            "last_http_status": self.last_http_status,
            "response_size_bytes": self.response_size_bytes,
            "response_size_complete": self.response_size_complete,
            "fetch_state": self.fetch_state,
            "poll_reason": self.poll_reason,
            "poll_interval_seconds": self.update_interval.total_seconds(),
        }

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
                self.fetch_state = "cached"
                return self.data
            self.fetch_state = "deferred"
            remaining = max(1, ceil(self._not_before - monotonic()))
            _LOGGER.debug(
                "Operational HTTP request deferred for %s seconds; no request sent", remaining
            )
            raise UpdateFailed("operational feed request is deferred", retry_after=remaining)
        self.last_attempt = datetime.now(UTC)
        self.fetch_state = "requesting"
        self.last_http_status = self.response_size_bytes = None
        self.response_size_complete = False
        try:
            async with self._session.get(
                VEZEMO_URL,
                headers={
                    "User-Agent": "ha-ukrzaliznytsia/0.2 (+https://github.com/rodion981/ha-ukrzaliznytsia)"
                },
                timeout=ClientTimeout(total=15),
                allow_redirects=False,
            ) as response:
                self.last_http_status = response.status
                if response.status != 200:
                    wait = 21600 if response.status in (401, 403) else 0
                    if response.status == 429:
                        wait = _retry_after(response.headers.get("Retry-After"))
                    raise self._failure(
                        f"operational feed returned HTTP {response.status}", minimum=wait
                    )
                content = bytearray()
                self.response_size_bytes = 0
                async for chunk in response.content.iter_chunked(65536):
                    self.response_size_bytes += len(chunk)
                    if self.response_size_bytes > _MAX_BYTES:
                        raise self._failure(
                            f"operational document exceeds {_MAX_BYTES} decoded bytes"
                        )
                    content.extend(chunk)
                self.response_size_complete = True
            received = datetime.now(UTC)
            result = await asyncio.to_thread(parse_vezemo, content.decode("utf-8"), received)
        except TimeoutError:
            raise self._failure("operational HTTP request timed out") from None
        except ClientError as err:
            raise self._failure(
                f"operational HTTP transport failure ({type(err).__name__})"
            ) from None
        except UnicodeError:
            raise self._failure("operational response is not valid UTF-8") from None
        except TimetableError as err:
            # Parser errors are fixed descriptions, with no HTML or request metadata.
            raise self._failure(f"operational HTML rejected: {err}") from None
        self.last_success = received
        self._failures = 0
        self.last_error = None
        self.next_retry_at = None
        self.fetch_state = "success"
        remaining = result.published_at + FORECAST_TTL - received
        if not result.observations:
            self.update_interval, self.poll_reason = _IDLE, "idle"
        elif remaining < timedelta(0):
            self.update_interval, self.poll_reason = _ACTIVE, "stale"
        elif self._last_publication is not None and result.published_at <= self._last_publication:
            self.update_interval, self.poll_reason = _ACTIVE, "unchanged"
        else:
            self.update_interval = max(
                _MIN_ACTIVE, min(_ACTIVE, timedelta(seconds=int(remaining.total_seconds() / 2)))
            )
            self.poll_reason = "fresh"
        if self._last_publication is None or result.published_at > self._last_publication:
            self._last_publication = result.published_at
        self._not_before = monotonic() + self.update_interval.total_seconds()
        return result
