"""Tests for login and reauth handling in the integration setup."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import pytest
from homeassistant.config_entries import ConfigEntryNotReady
from homeassistant.exceptions import ConfigEntryAuthFailed
from wyzeapy.exceptions import RateLimitError, RefreshTokenError

from custom_components import wyzeapi
from custom_components.wyzeapi.const import (
    ACCESS_TOKEN,
    API_KEY,
    KEY_ID,
    REFRESH_TIME,
    REFRESH_TOKEN,
)


class StopSetup(Exception):
    """Ends setup right after login, before platforms and device cleanup."""


def make_entry():
    return SimpleNamespace(
        entry_id="entry-id",
        data={
            "username": "user@example.com",
            "password": "hunter2",
            KEY_ID: "key-id",
            API_KEY: "api-key",
            ACCESS_TOKEN: "access",
            REFRESH_TOKEN: "refresh",
            REFRESH_TIME: "1.0",
        },
        options={},
        async_start_reauth=Mock(),
        async_on_unload=Mock(),
    )


def make_client(login_error=None):
    return SimpleNamespace(
        login=AsyncMock(side_effect=login_error),
        register_for_token_callback=Mock(),
        register_for_auth_failure_callback=Mock(),
        unregister_for_auth_failure_callback=Mock(),
    )


async def run_setup(hass, entry, client, setup_coordinators=None):
    if setup_coordinators is None:
        setup_coordinators = AsyncMock(side_effect=StopSetup)
    with (
        patch.object(wyzeapi.Wyzeapy, "create", AsyncMock(return_value=client)),
        patch.object(wyzeapi, "TokenManager"),
        patch.object(wyzeapi, "setup_coordinators", setup_coordinators),
        patch.object(wyzeapi, "WyzeHubSensorCoordinator"),
    ):
        return await wyzeapi.async_setup_entry(hass, entry)


@pytest.mark.asyncio
async def test_rejected_token_while_running_starts_reauth() -> None:
    hass = SimpleNamespace(data={})
    entry = make_entry()
    client = make_client()

    with pytest.raises(StopSetup):
        await run_setup(hass, entry, client)

    # wyzeapy calls this from its update loops when Wyze rejects the token.
    (callback,) = client.register_for_auth_failure_callback.call_args.args
    callback()
    entry.async_start_reauth.assert_called_once_with(hass)

    # Unloading the entry unregisters the callback.
    (unregister,) = entry.async_on_unload.call_args.args
    unregister()
    client.unregister_for_auth_failure_callback.assert_called_once_with(callback)


@pytest.mark.asyncio
async def test_rejected_token_at_login_raises_auth_failed() -> None:
    client = make_client(RefreshTokenError("2002", "refresh token is error"))

    with pytest.raises(ConfigEntryAuthFailed):
        await run_setup(SimpleNamespace(data={}), make_entry(), client)

    # Setup already reports this one, so the callback is not registered yet.
    client.register_for_auth_failure_callback.assert_not_called()


@pytest.mark.asyncio
async def test_rate_limited_login_retries_later() -> None:
    client = make_client(RateLimitError("429"))

    with pytest.raises(ConfigEntryNotReady) as exc_info:
        await run_setup(SimpleNamespace(data={}), make_entry(), client)

    # Wait out the block instead of retrying every 10 minutes.
    assert exc_info.value.retry_after == wyzeapi.RATE_LIMIT_RETRY_AFTER


@pytest.mark.asyncio
async def test_rate_limited_after_login_retries_later() -> None:
    # Any Wyze call before the platforms start, here the lock coordinators.
    failing = AsyncMock(side_effect=RateLimitError("429"))

    with pytest.raises(ConfigEntryNotReady) as exc_info:
        await run_setup(SimpleNamespace(data={}), make_entry(), make_client(), failing)

    assert exc_info.value.retry_after == wyzeapi.RATE_LIMIT_RETRY_AFTER


@pytest.mark.asyncio
async def test_rejected_token_after_login_raises_auth_failed() -> None:
    failing = AsyncMock(side_effect=RefreshTokenError("2002", "refresh token is error"))

    with pytest.raises(ConfigEntryAuthFailed):
        await run_setup(SimpleNamespace(data={}), make_entry(), make_client(), failing)


@pytest.mark.asyncio
async def test_device_list_is_fetched_before_platforms_set_up() -> None:
    fetched = []

    async def unique_device_ids():
        fetched.append("devices")
        return {"AA:BB"}

    async def hms_service():
        fetched.append("hms")
        return SimpleNamespace(hms_id=None)

    async def sensor_service():
        fetched.append("sensors")
        return SimpleNamespace(get_sensors=AsyncMock(return_value=[]))

    def forward(entry, platforms):
        # The lookups ran inside setup's error handling, before any platform.
        assert fetched == ["devices", "hms", "sensors"]
        raise StopSetup

    client = make_client()
    client.unique_device_ids = unique_device_ids()
    client.hms_service = hms_service()
    client.sensor_service = sensor_service()
    hass = SimpleNamespace(
        data={},
        config_entries=SimpleNamespace(
            async_update_entry=Mock(),
            async_forward_entry_setups=AsyncMock(side_effect=forward),
        ),
    )

    with pytest.raises(StopSetup):
        await run_setup(hass, make_entry(), client, AsyncMock())

    hass.config_entries.async_forward_entry_setups.assert_awaited_once()
