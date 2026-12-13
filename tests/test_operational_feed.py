"""Offline tests for shared operational-feed requests and source failures."""

import asyncio
from datetime import UTC, datetime, timedelta
from unittest.mock import Mock, patch

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.helpers.update_coordinator import UpdateFailed

from custom_components.ukrzaliznytsia.operational_feed import OperationalFeed
from custom_components.ukrzaliznytsia.vezemo import VezemoObservation, VezemoSnapshot


class Response:
    def __init__(self, status, body=b"ok", headers=None):
        self.status = status
        self.body = body
        self.headers = headers or {}
        self.content = self

    async def __aenter__(self):
        await asyncio.sleep(0)
        return self

    async def __aexit__(self, *_args):
        return None

    async def iter_chunked(self, _size):
        yield self.body


def make_feed(tmp_path, response):
    hass = HomeAssistant(str(tmp_path))
    session = Mock()
    session.get.return_value = response
    with patch(
        "custom_components.ukrzaliznytsia.operational_feed.async_create_clientsession",
        return_value=session,
    ):
        feed = OperationalFeed(hass)
    return hass, feed, session


def test_shared_lock_and_cached_response_avoid_duplicate_requests(tmp_path):
    async def run():
        hass, feed, session = make_feed(tmp_path, Response(200))
        now = datetime.now(UTC)
        observation = VezemoObservation("6626", None, "A", "B", "delayed")
        snapshot = VezemoSnapshot(now, now, (observation,))
        with patch(
            "custom_components.ukrzaliznytsia.operational_feed.parse_vezemo",
            return_value=snapshot,
        ):
            await asyncio.gather(feed.async_refresh(), feed.async_refresh())
        assert feed.data is snapshot
        assert session.get.call_count == 1
        assert session.get.call_args.kwargs["allow_redirects"] is False
        assert feed.last_success is not None
        assert feed.update_interval == timedelta(minutes=30)
        await hass.async_stop(force=True)

    asyncio.run(run())


@pytest.mark.parametrize(
    ("status", "headers", "minimum"),
    [(429, {"Retry-After": "7200"}, 7200), (403, {}, 21600)],
)
def test_rate_limits_and_denied_access_delay_retries(tmp_path, status, headers, minimum):
    async def run():
        hass, feed, session = make_feed(tmp_path, Response(status, headers=headers))
        with patch("custom_components.ukrzaliznytsia.operational_feed.monotonic", return_value=100):
            with pytest.raises(UpdateFailed, match=f"HTTP {status}"):
                await feed._async_update_data()
            assert feed._not_before == 100 + minimum
            assert feed.update_interval == timedelta(seconds=minimum)
            with pytest.raises(UpdateFailed, match="deferred"):
                await feed._async_update_data()
        assert session.get.call_count == 1
        await hass.async_stop(force=True)

    asyncio.run(run())


def test_invalid_response_preserves_cached_data_and_enters_backoff(tmp_path):
    async def run():
        hass, feed, session = make_feed(tmp_path, Response(200, b"invalid html"))
        now = datetime.now(UTC)
        cached = VezemoSnapshot(now, now, ())
        feed.data = cached
        await feed.async_refresh()
        assert feed.data is cached
        assert not feed.last_update_success
        assert feed.update_interval == timedelta(minutes=30)
        with pytest.raises(UpdateFailed, match="deferred"):
            await feed._async_update_data()
        assert session.get.call_count == 1
        await hass.async_stop(force=True)

    asyncio.run(run())
