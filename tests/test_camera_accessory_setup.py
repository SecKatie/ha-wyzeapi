"""Set up accessory platforms using real library devices without cloud access."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from wyzeapy.services.bulb_service import Bulb
from wyzeapy.services.camera_service import Camera

from custom_components.wyzeapi import cover, light
from custom_components.wyzeapi.const import CONF_CLIENT, DOMAIN


def camera(mac, model, params):
    return Camera(
        {
            "mac": mac,
            "nickname": mac,
            "product_type": "Camera",
            "product_model": model,
            "device_params": params,
        }
    )


def setup_context(cameras, bulbs=()):
    camera_service = asyncio.get_running_loop().create_future()
    camera_service.set_result(
        SimpleNamespace(get_cameras=AsyncMock(return_value=cameras))
    )
    bulb_service = asyncio.get_running_loop().create_future()
    bulb_service.set_result(SimpleNamespace(get_bulbs=AsyncMock(return_value=bulbs)))
    client = SimpleNamespace(camera_service=camera_service, bulb_service=bulb_service)
    entry = SimpleNamespace(entry_id="entry", options={})
    hass = SimpleNamespace(data={DOMAIN: {entry.entry_id: {CONF_CLIENT: client}}})
    return hass, entry


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "params",
    [
        {},
        {"dongle_product_model": None},
        {"dongle_product_model": ""},
        {"dongle_product_model": "UNKNOWN"},
    ],
)
async def test_cover_setup_skips_non_accessory_cameras_and_keeps_garage(params):
    hass, entry = setup_context(
        [
            camera("plain", "WYZE_CAKP2JFUS", params),
            camera("garage", "WYZE_CAKP2JFUS", {"dongle_product_model": "HL_CGDC"}),
        ]
    )
    add = Mock()

    await cover.async_setup_entry(hass, entry, add)

    entities, update = add.call_args.args
    assert update is True
    assert [entity.device_info["name"] for entity in entities] == ["garage"]
    assert entities[0].extra_state_attributes["device model"] == (
        "WYZE_CAKP2JFUS.HL_CGDC"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "params",
    [
        {},
        {"dongle_product_model": None},
        {"dongle_product_model": ""},
        {"dongle_product_model": "UNKNOWN"},
    ],
)
async def test_light_setup_skips_non_accessories_and_keeps_supported_lights(params):
    cameras = [
        camera("plain-v3", "WYZE_CAKP2JFUS", params),
        camera("plain-v4", "HL_CAM4", params),
        camera("flood", "WYZE_CAKP2JFUS", {"dongle_product_model": "HL_CFL"}),
        camera("socket-v3", "WYZE_CAKP2JFUS", {"dongle_product_model": "HL_CAM3SS"}),
        camera("socket-v4", "HL_CAM4", {"dongle_product_model": "HL_CAM3SS"}),
        camera("bulbcam", "HL_BC", params),
        camera("flood-pro", "LD_CFP", params),
        camera("flood-v2", "HL_CFL2", params),
        camera("spot", "AN_RSCW", params),
    ]
    bulb = Bulb(
        {
            "mac": "bulb",
            "nickname": "Bulb",
            "product_type": "Light",
            "product_model": "WLPA19",
            "device_params": {"ip": "192.0.2.1"},
        }
    )
    hass, entry = setup_context(cameras, [bulb])
    add = Mock()

    await light.async_setup_entry(hass, entry, add)

    entities, update = add.call_args.args
    assert update is True
    assert [entity.unique_id for entity in entities] == [
        "bulb",
        "flood-floodlight",
        "socket-v3-lampsocket",
        "socket-v4-lampsocket",
        "bulbcam-bulbcam",
        "flood-pro-floodlight",
        "flood-v2-floodlight",
        "spot-spotlight",
    ]
