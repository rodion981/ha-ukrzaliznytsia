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
        assert timedelta(minutes=15) <= feed.update_interval <= timedelta(minutes=22, seconds=30)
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
            assert feed.poll_reason == "backoff"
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


def test_deferred_refresh_keeps_original_timer_and_recovers_automatically(tmp_path, caplog):
    async def run():
        hass, feed, session = make_feed(tmp_path, Response(200, b"bad HTML"))
        remove = feed.async_add_listener(lambda: None)
        snapshot = VezemoSnapshot(datetime.now(UTC), datetime.now(UTC), ())
        clock = "custom_components.ukrzaliznytsia.operational_feed.monotonic"
        try:
            with patch(clock, return_value=100):
                await feed.async_refresh()
            failure = feed.request_diagnostics()
            assert failure["last_http_status"] == 200
            assert failure["response_size_bytes"] == 8
            assert failure["response_size_complete"]
            assert "heading or table missing" in failure["last_error"]
            assert failure["last_error"] in caplog.text and "bad HTML" not in caplog.text
            with (
                patch(clock, return_value=700),
                patch.object(hass.loop, "call_at", wraps=hass.loop.call_at) as timers,
            ):
                await feed.async_refresh()
                timer = next(
                    call
                    for call in timers.call_args_list
                    if getattr(call.args[1], "__name__", "") == "__wrap_handle_refresh_interval"
                )
            remaining = timer.args[0] - hass.loop.time()
            assert 1198 <= remaining <= 1201
            state = feed.request_diagnostics()
            assert state == {**failure, "fetch_state": "deferred"}
            assert session.get.call_count == 1
            feed._async_unsub_refresh()
            with (
                patch(clock, return_value=1900),
                patch(
                    "custom_components.ukrzaliznytsia.operational_feed.parse_vezemo",
                    return_value=snapshot,
                ),
            ):
                timer.args[1](*timer.args[2:])
                await hass.async_block_till_done(wait_background_tasks=True)
            assert feed.data is snapshot and feed.last_update_success
            assert session.get.call_count == 2
            recovered = feed.request_diagnostics()
            assert recovered["last_attempt"] != failure["last_attempt"]
            assert recovered["consecutive_failures"] == 0
            assert recovered["last_error"] is recovered["next_retry_at"] is None
            assert recovered["fetch_state"] == "success"
        finally:
            remove()
            await hass.async_stop(force=True)

    asyncio.run(run())


def test_decoded_size_limit_and_http_failure_diagnostics(tmp_path):
    async def run():
        hass, feed, _ = make_feed(tmp_path, Response(200, b"x" * 2_000_001))
        try:
            with pytest.raises(UpdateFailed, match="2000000 decoded bytes"):
                await feed._async_update_data()
            state = feed.request_diagnostics()
            assert state["response_size_bytes"] == 2_000_001
            assert state["response_size_complete"] is False
            assert state["last_http_status"] == 200
            assert state["last_attempt"] is not None
        finally:
            await hass.async_stop(force=True)

    asyncio.run(run())


def test_adaptive_intervals_for_fresh_unchanged_and_stale_publications(tmp_path):
    async def run():
        hass, feed, _ = make_feed(tmp_path, Response(200))
        now = datetime.now(UTC)
        observation = VezemoObservation("6626", None, "A", "B", "delayed")
        snapshot = VezemoSnapshot(now - timedelta(minutes=20), now, (observation,))
        try:
            with patch(
                "custom_components.ukrzaliznytsia.operational_feed.parse_vezemo",
                return_value=snapshot,
            ):
                await feed._async_update_data()
                assert feed.update_interval == timedelta(minutes=15)
                assert feed.request_diagnostics()["poll_reason"] == "fresh"
                feed._not_before = 0
                await feed._async_update_data()
                assert feed.update_interval == timedelta(minutes=30)
                assert feed.request_diagnostics()["poll_reason"] == "unchanged"
                feed._not_before = 0
                stale = VezemoSnapshot(now - timedelta(hours=1), now, (observation,))
                with patch(
                    "custom_components.ukrzaliznytsia.operational_feed.parse_vezemo",
                    return_value=stale,
                ):
                    await feed._async_update_data()
                assert feed.update_interval == timedelta(minutes=30)
                assert feed.request_diagnostics()["poll_reason"] == "stale"
                feed._not_before = 0
                with patch(
                    "custom_components.ukrzaliznytsia.operational_feed.parse_vezemo",
                    return_value=VezemoSnapshot(now, now, ()),
                ):
                    await feed._async_update_data()
                    assert feed.update_interval == timedelta(hours=1)
                    assert feed.poll_reason == "idle"
        finally:
            await hass.async_stop(force=True)

    asyncio.run(run())
