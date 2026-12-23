"""Tests for local-first switching of camera lights."""

from unittest.mock import AsyncMock, Mock, patch

import pytest
from homeassistant.core import HomeAssistant
from wyzeapy.services.camera_service import Camera

from custom_components.wyzeapi import light


def _entity(model: str, light_type: str):
    camera = Camera(
        {
            "mac": "AA:BB:CC:DD:EE:FF",
            "nickname": "Test Cam",
            "product_type": "Camera",
            "product_model": model,
        }
    )
    camera.floodlight = False
    service = Mock(floodlight_on=AsyncMock(), floodlight_off=AsyncMock())
    entity = light.WyzeCamerafloodlight(camera, service, light_type)
    entity.hass = Mock(spec=HomeAssistant)
    entity.async_schedule_update_ha_state = Mock()
    return entity, camera, service


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "model,light_type", [("HL_BC", "bulbcam"), ("HL_CFL2", "floodlight")]
)
@pytest.mark.parametrize("on", [True, False])
async def test_local_first_skips_cloud(model, light_type, on) -> None:
    """A confirmed local command is used alone and the state is optimistic."""
    entity, camera, service = _entity(model, light_type)
    camera.floodlight = not on
    with patch.object(light, "async_set_light", AsyncMock(return_value=True)) as local:
        await (entity.async_turn_on() if on else entity.async_turn_off())
    local.assert_awaited_once_with(entity.hass, camera, on)
    service.floodlight_on.assert_not_awaited()
    service.floodlight_off.assert_not_awaited()
    assert camera.floodlight is on
    assert entity._just_updated
    entity.async_schedule_update_ha_state.assert_called_once()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "model,light_type", [("HL_BC", "bulbcam"), ("HL_CFL2", "floodlight")]
)
async def test_falls_back_to_cloud_when_local_fails(model, light_type) -> None:
    """Local returning False leads to the normal cloud call."""
    entity, camera, service = _entity(model, light_type)
    with patch.object(light, "async_set_light", AsyncMock(return_value=False)):
        await entity.async_turn_on()
        service.floodlight_on.assert_awaited_once_with(camera)
        assert camera.floodlight is True
        await entity.async_turn_off()
    service.floodlight_off.assert_awaited_once_with(camera)
    assert camera.floodlight is False


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "model,light_type",
    [("LD_CFP", "floodlight"), ("AN_RSCW", "spotlight"), ("HL_CAM4", "lampsocket")],
)
async def test_other_models_never_use_local(model, light_type) -> None:
    """Models outside LOCAL_LIGHT_MODELS go straight to the cloud."""
    entity, camera, service = _entity(model, light_type)
    with patch.object(light, "async_set_light", AsyncMock(return_value=True)) as local:
        await entity.async_turn_on()
        await entity.async_turn_off()
    local.assert_not_awaited()
    service.floodlight_on.assert_awaited_once_with(camera)
    service.floodlight_off.assert_awaited_once_with(camera)
