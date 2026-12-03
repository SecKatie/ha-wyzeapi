"""Regression tests for short-lived WebRTC credentials."""

import asyncio
from datetime import timedelta
import logging
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, Mock

import pytest
from homeassistant.exceptions import HomeAssistantError

from custom_components.wyzeapi import camera as camera_module
from custom_components.wyzeapi.camera import WyzeCamera


@pytest.fixture
def camera(monkeypatch):
    """Create a real camera entity with a fake clock and cloud service."""
    clock = SimpleNamespace(now=0.0)
    monkeypatch.setattr(camera_module, "monotonic", lambda: clock.now)

    async def stream_info(_device):
        return {
            "signaling_url": f"wss://example.invalid/{clock.now}",
            "ice_servers": [
                {
                    "url": "turn:example.invalid:3478",
                    "username": str(clock.now),
                    "credential": "test-password",
                }
            ],
        }

    service = SimpleNamespace(get_stream_info=AsyncMock(side_effect=stream_info))
    device = SimpleNamespace(
        nickname="Test camera",
        mac="test-camera",
        product_model="WYZE_CAKP2JFUS",
        available=True,
        on=True,
    )
    entity = WyzeCamera(service, device)
    entity.hass = cast(
        Any, SimpleNamespace(async_create_task=Mock(side_effect=asyncio.create_task))
    )
    return SimpleNamespace(entity=entity, clock=clock, service=service, device=device)


def client_username(entity):
    """Read credentials through Home Assistant's client-config callback."""
    config = entity._async_get_webrtc_client_configuration()
    return config.configuration.ice_servers[0].username


async def _start_timer(camera, monkeypatch):
    """Add the entity to a fake hass and return its refresh tick and unsubscribe."""
    unsubscribe = Mock()
    timer = Mock(return_value=unsubscribe)
    monkeypatch.setattr(camera_module, "async_track_time_interval", timer)
    monkeypatch.setattr(camera_module, "async_dispatcher_connect", Mock())
    camera.entity.async_on_remove = Mock()
    await camera.entity.async_added_to_hass()
    _, tick, interval = timer.call_args.args
    assert interval == timedelta(seconds=60)
    camera.entity.async_on_remove.assert_any_call(unsubscribe)
    return tick


async def _run_ticks(camera, tick, until):
    """Fire the refresh timer once a minute up to `until` seconds."""
    for second in range(60, until + 1, 60):
        camera.clock.now = float(second)
        tick(None)
        if camera.entity._config_task is not None:
            await camera.entity._config_task


@pytest.mark.asyncio
async def test_idle_camera_makes_no_wyze_calls(camera, monkeypatch):
    """Nobody viewing the camera means no get_stream_info calls from the timer."""
    await camera.entity.config_fetch()
    tick = await _start_timer(camera, monkeypatch)

    await _run_ticks(camera, tick, 3600)

    camera.service.get_stream_info.assert_awaited_once()


@pytest.mark.asyncio
async def test_viewed_camera_stays_warm_for_ten_minutes(camera, monkeypatch):
    """After a view, credentials are refreshed before they expire, then left alone."""
    entity = camera.entity
    await entity.config_fetch()
    tick = await _start_timer(camera, monkeypatch)
    assert client_username(entity) == "0.0"  # Someone opens the camera at t=0.

    await _run_ticks(camera, tick, 540)
    # Refreshed every two minutes, so the cache never reached the 180s limit.
    assert entity._cached_config_at == 480.0
    assert camera.service.get_stream_info.await_count == 5

    await _run_ticks(camera, tick, 1200)
    # Ten minutes after the view, the timer stops calling Wyze.
    assert camera.service.get_stream_info.await_count == 5


@pytest.mark.asyncio
@pytest.mark.parametrize("age", [0, 179.9])
async def test_fresh_client_config_does_not_fetch(camera, age):
    """A fresh cache is immediately usable by the synchronous callback."""
    await camera.entity.config_fetch()
    camera.clock.now = age
    assert client_username(camera.entity) == "0.0"
    camera.service.get_stream_info.assert_awaited_once()
    camera.entity.hass.async_create_task.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("age", [180, 3600])
async def test_expired_credentials_are_rejected_and_recovered(camera, age):
    """Do not supply stale credentials while a replacement is being fetched."""
    entity = camera.entity
    await entity.config_fetch()
    camera.clock.now = age

    for _ in range(3):
        with pytest.raises(HomeAssistantError, match="refreshing"):
            client_username(entity)

    entity.hass.async_create_task.assert_called_once()
    await entity._config_task
    assert client_username(entity) == str(age)
    assert camera.service.get_stream_info.await_count == 2


@pytest.mark.asyncio
async def test_missing_cache_recovers_on_retry(camera):
    """A failed startup fetch can recover without an integration reload."""
    with pytest.raises(HomeAssistantError, match="refreshing"):
        client_username(camera.entity)
    await camera.entity._config_task
    assert client_username(camera.entity) == "0.0"


@pytest.mark.asyncio
async def test_failed_refresh_preserves_age_and_recovers(camera, caplog):
    """A cloud error must not make old credentials appear fresh or leak secrets."""
    entity = camera.entity
    await entity.config_fetch()
    cached = entity._cached_config
    fetch = camera.service.get_stream_info.side_effect
    camera.service.get_stream_info.side_effect = ConnectionError("secret-signed-url")
    camera.clock.now = 180

    with caplog.at_level(logging.WARNING):
        await entity._async_refresh_webrtc_config()
        with pytest.raises(HomeAssistantError, match="refreshing"):
            client_username(entity)
        await entity._config_task

    assert entity._cached_config is cached
    assert entity._cached_config_at == 0
    assert "ConnectionError" in caplog.text
    assert "secret-signed-url" not in caplog.text

    camera.service.get_stream_info.side_effect = fetch
    entity._async_schedule_webrtc_config_refresh()
    await entity._config_task
    assert client_username(entity) == "180"


@pytest.mark.asyncio
@pytest.mark.parametrize("attribute", ["available", "on"])
async def test_unavailable_or_powered_off_camera_is_not_polled(camera, attribute):
    """Periodic refresh must not request a stream from an offline/off camera."""
    setattr(camera.device, attribute, False)
    camera.entity._async_schedule_webrtc_config_refresh()
    await camera.entity._config_task
    camera.service.get_stream_info.assert_not_awaited()


@pytest.mark.asyncio
async def test_refresh_skips_inflight_fetch(camera):
    """A periodic refresh must not queue behind an existing stream-info fetch."""
    entered = asyncio.Event()
    release = asyncio.Event()

    async def fetch(_device):
        entered.set()
        await release.wait()
        return {"ice_servers": []}

    camera.service.get_stream_info.side_effect = fetch
    task = asyncio.create_task(camera.entity.config_fetch())
    try:
        await entered.wait()
        await camera.entity._async_refresh_webrtc_config()
        camera.service.get_stream_info.assert_awaited_once()
    finally:
        release.set()
        await task


@pytest.mark.asyncio
async def test_periodic_and_client_requests_share_one_refresh(camera):
    """A timer tick and concurrent client requests do not duplicate API calls."""
    entity = camera.entity
    entity._async_schedule_webrtc_config_refresh()
    for _ in range(3):
        entity._async_schedule_webrtc_config_refresh()
        with pytest.raises(HomeAssistantError, match="refreshing"):
            client_username(entity)
    await entity._config_task
    camera.service.get_stream_info.assert_awaited_once()


@pytest.mark.asyncio
async def test_timeout_does_not_renew_cache(camera, monkeypatch):
    """A stalled fetch releases the lock and keeps the old cache timestamp."""
    entity = camera.entity
    await entity.config_fetch()
    cached = entity._cached_config
    camera.clock.now = 200

    async def stalled_fetch(_device):
        await asyncio.Future()

    camera.service.get_stream_info.side_effect = stalled_fetch
    real_timeout = asyncio.timeout
    # Exercise cancellation without waiting 20 real seconds in the suite.
    monkeypatch.setattr(camera_module.asyncio, "timeout", lambda _: real_timeout(0))
    await entity._async_refresh_webrtc_config()
    assert entity._cached_config is cached
    assert entity._cached_config_at == 0
    assert not entity._config_lock.locked()


@pytest.mark.asyncio
async def test_unload_cancels_periodic_refresh(camera):
    """Unload cancels an active timer-triggered request, not only recovery tasks."""
    entered = asyncio.Event()

    async def stalled_fetch(_device):
        entered.set()
        await asyncio.Future()

    camera.service.get_stream_info.side_effect = stalled_fetch
    camera.entity._async_schedule_webrtc_config_refresh()
    await entered.wait()
    await camera.entity.async_will_remove_from_hass()
    assert camera.entity._config_task.cancelled()
    assert not camera.entity._config_lock.locked()
    assert camera.entity._cached_config is None


@pytest.mark.asyncio
async def test_each_offer_fetches_new_signaling_config(camera, monkeypatch):
    """Refresh of the ICE cache does not reuse a signaling URL across offers."""
    entity = camera.entity
    await entity.config_fetch()
    session = Mock(send_offer=AsyncMock())
    constructor = Mock(return_value=session)
    monkeypatch.setattr(camera_module, "WyzeCameraWebRTCSession", constructor)
    send_message = Mock()

    for second in [30, 40]:
        camera.clock.now = second
        await entity.async_handle_async_webrtc_offer(
            "test-offer", str(second), send_message
        )
        config = constructor.call_args.args[3]
        assert config["signaling_url"] == f"wss://example.invalid/{second}"
        assert client_username(entity) == str(second)

    assert camera.service.get_stream_info.await_count == 3
