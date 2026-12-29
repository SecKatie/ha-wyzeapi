"""Tests for Wyze camera platform setup."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from wyzeapy.exceptions import AccessTokenError, UnknownApiError

from custom_components.wyzeapi import camera as camera_module
from custom_components.wyzeapi.camera import WyzeCamera
from custom_components.wyzeapi.const import CONF_CLIENT, DOMAIN


def _camera(mac: str, nickname: str) -> SimpleNamespace:
    """Return a representative camera device."""
    return SimpleNamespace(
        mac=mac,
        nickname=nickname,
        product_model="WYZE_CAKP2JFUS",
        available=True,
        on=True,
    )


def _hass_and_client(service: SimpleNamespace) -> tuple[SimpleNamespace, ...]:
    """Return (hass, config_entry) wired to the given camera service."""
    service_future: asyncio.Future = asyncio.Future()
    service_future.set_result(service)
    client = SimpleNamespace(camera_service=service_future)
    config_entry = SimpleNamespace(entry_id="entry-id")
    tasks: list[asyncio.Task] = []

    def create_task(coro, *, name: str | None = None) -> asyncio.Task:
        task = asyncio.create_task(coro, name=name)
        tasks.append(task)
        return task

    hass = SimpleNamespace(
        data={DOMAIN: {config_entry.entry_id: {CONF_CLIENT: client}}},
        async_create_task=Mock(side_effect=create_task),
        tasks=tasks,
    )
    return hass, config_entry


@pytest.mark.asyncio
async def test_setup_entry_adds_cameras() -> None:
    """Cameras that update cleanly are added and refreshed in the background."""
    good = _camera("AA:BB:CC:DD:EE:FF", "Front Door")
    refreshed = _camera("AA:BB:CC:DD:EE:FF", "Front Door HD")
    service = SimpleNamespace(
        get_cameras=AsyncMock(return_value=[good]),
        update=AsyncMock(return_value=refreshed),
        get_stream_info=AsyncMock(return_value={"ice_servers": []}),
    )
    hass, config_entry = _hass_and_client(service)
    async_add_entities = Mock()

    await camera_module.async_setup_entry(hass, config_entry, async_add_entities)
    await asyncio.gather(*hass.tasks)

    entities, _ = async_add_entities.call_args.args
    assert len(entities) == 1
    assert isinstance(entities[0], WyzeCamera)
    assert entities[0].name == "Front Door HD"


@pytest.mark.asyncio
async def test_setup_entry_survives_a_camera_that_cannot_be_updated() -> None:
    """A device-specific failure must not prevent other cameras from loading."""
    bad = _camera("11:22:33:44:55:66", "Deleted Cam")
    good = _camera("AA:BB:CC:DD:EE:FF", "Front Door")

    async def update(device: SimpleNamespace) -> SimpleNamespace:
        if device is bad:
            raise UnknownApiError("3005", "unauthorized operation")
        return device

    service = SimpleNamespace(
        get_cameras=AsyncMock(return_value=[bad, good]),
        update=AsyncMock(side_effect=update),
        get_stream_info=AsyncMock(return_value={"ice_servers": []}),
    )
    hass, config_entry = _hass_and_client(service)
    async_add_entities = Mock()

    await camera_module.async_setup_entry(hass, config_entry, async_add_entities)
    await asyncio.gather(*hass.tasks)

    entities, _ = async_add_entities.call_args.args
    names = {entity.name for entity in entities}
    assert "Front Door" in names, "a healthy camera must still be added"
    assert "Deleted Cam" in names, "the failing camera is kept, just not updated"
    assert len(entities) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["update", "get_stream_info"])
async def test_setup_entry_survives_an_expired_token(stage) -> None:
    """An expired access token on one camera is logged, not fatal.

    wyzeapy marks the token expired and refreshes it on the next call, so the
    camera is still added and setup carries on.
    """
    device = _camera("AA:BB:CC:DD:EE:FF", "Front Door")
    service = SimpleNamespace(
        get_cameras=AsyncMock(return_value=[device]),
        update=AsyncMock(return_value=device),
        get_stream_info=AsyncMock(return_value={"ice_servers": []}),
    )
    getattr(service, stage).side_effect = AccessTokenError(
        "2001",
        "Access Token expired, attempting to refresh",
    )
    hass, config_entry = _hass_and_client(service)
    async_add_entities = Mock()

    await camera_module.async_setup_entry(hass, config_entry, async_add_entities)
    await asyncio.gather(*hass.tasks)

    entities, _ = async_add_entities.call_args.args
    assert [entity.name for entity in entities] == ["Front Door"]


@pytest.mark.asyncio
async def test_setup_entry_prefetches_before_registering_without_waiting_on_update(
    monkeypatch,
) -> None:
    """Initial ICE configs finish before entity registration while updates run after."""
    monkeypatch.setattr(camera_module, "CAMERA_INITIAL_CONFIG_TIMEOUT", 0.01)
    slow = _camera("11:22:33:44:55:66", "Offline Cam")
    healthy = _camera("AA:BB:CC:DD:EE:FF", "Porch")
    update_gate = asyncio.Event()

    async def stream_info(device: SimpleNamespace) -> dict:
        if device is slow:
            await asyncio.Future()
        return {
            "ice_servers": [
                {
                    "url": "turn:example.invalid:3478",
                    "username": "user",
                    "credential": "secret",
                }
            ]
        }

    async def update(device: SimpleNamespace) -> SimpleNamespace:
        await update_gate.wait()
        return device

    service = SimpleNamespace(
        get_cameras=AsyncMock(return_value=[slow, healthy]),
        update=AsyncMock(side_effect=update),
        get_stream_info=AsyncMock(side_effect=stream_info),
    )
    hass, config_entry = _hass_and_client(service)
    async_add_entities = Mock()

    await camera_module.async_setup_entry(hass, config_entry, async_add_entities)

    entities, _ = async_add_entities.call_args.args
    by_name = {entity.name: entity for entity in entities}
    assert by_name["Porch"]._cached_config is not None
    assert by_name["Offline Cam"]._cached_config is None
    service.update.assert_not_awaited()

    update_gate.set()
    await asyncio.gather(*hass.tasks)
    assert service.update.await_count == 2
