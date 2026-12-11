"""Tests for the Wyze camera Restart button."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from aiohttp.client_exceptions import ClientConnectionError
from homeassistant.components.button import ButtonDeviceClass
from homeassistant.exceptions import HomeAssistantError

from custom_components.wyzeapi import button as button_module
from custom_components.wyzeapi.button import WyzeCameraRestartButton
from custom_components.wyzeapi.const import CONF_CLIENT, DOMAIN


def _camera(mac: str, model: str = "WYZE_CAKP2JFUS") -> SimpleNamespace:
    """Return a representative camera device."""
    return SimpleNamespace(mac=mac, nickname=f"Cam {mac[-2:]}", product_model=model)


def _future(value: object) -> asyncio.Future:
    future: asyncio.Future = asyncio.Future()
    future.set_result(value)
    return future


def _hass(camera_service: object) -> tuple[SimpleNamespace, SimpleNamespace]:
    """Return (hass, config_entry) with no irrigation devices or plugs."""
    client = SimpleNamespace(
        irrigation_service=_future(
            SimpleNamespace(get_irrigations=AsyncMock(return_value=[]))
        ),
        switch_service=_future(
            SimpleNamespace(get_switches=AsyncMock(return_value=[]))
        ),
        camera_service=_future(camera_service),
    )
    config_entry = SimpleNamespace(entry_id="entry-id")
    hass = SimpleNamespace(
        data={DOMAIN: {config_entry.entry_id: {CONF_CLIENT: client}}}
    )
    return hass, config_entry


@pytest.mark.asyncio
async def test_each_camera_gets_a_restart_button() -> None:
    """Cameras on the run_action API get a button; devicemgmt models do not."""
    legacy = _camera("AA:BB:CC:DD:EE:01")
    devicemgmt = _camera(
        "AA:BB:CC:DD:EE:02", model=button_module.DEVICEMGMT_API_MODELS[0]
    )
    service = SimpleNamespace(
        get_cameras=AsyncMock(return_value=[legacy, devicemgmt]), restart=AsyncMock()
    )
    hass, config_entry = _hass(service)
    async_add_entities = Mock()

    await button_module.async_setup_entry(hass, config_entry, async_add_entities)

    buttons, _ = async_add_entities.call_args.args
    assert [b.unique_id for b in buttons] == ["AA:BB:CC:DD:EE:01 Restart button"]
    assert buttons[0].device_class is ButtonDeviceClass.RESTART


@pytest.mark.asyncio
async def test_no_restart_buttons_without_the_library_call() -> None:
    """A wyzeapy without CameraService.restart adds no Restart buttons."""
    service = SimpleNamespace(
        get_cameras=AsyncMock(return_value=[_camera("AA:BB:CC:DD:EE:01")])
    )
    hass, config_entry = _hass(service)
    async_add_entities = Mock()

    await button_module.async_setup_entry(hass, config_entry, async_add_entities)

    buttons, _ = async_add_entities.call_args.args
    assert buttons == []


@pytest.mark.asyncio
async def test_press_restarts_the_camera() -> None:
    """Pressing the button restarts that camera."""
    camera = _camera("AA:BB:CC:DD:EE:01")
    service = SimpleNamespace(restart=AsyncMock())

    await WyzeCameraRestartButton(service, camera).async_press()

    service.restart.assert_awaited_once_with(camera)


@pytest.mark.asyncio
async def test_press_reports_an_unreachable_cloud() -> None:
    """A connection failure becomes a Home Assistant error naming the camera."""
    camera = _camera("AA:BB:CC:DD:EE:01")
    service = SimpleNamespace(restart=AsyncMock(side_effect=ClientConnectionError()))

    with pytest.raises(HomeAssistantError, match="Cam 01"):
        await WyzeCameraRestartButton(service, camera).async_press()
