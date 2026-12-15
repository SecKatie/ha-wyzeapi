"""Tests for Agora ("lake") live view: credentials, websocket command, entity."""

import asyncio
import base64
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from homeassistant.components.camera import CameraEntityFeature
from wyzeapy.exceptions import UnknownApiError

from custom_components.wyzeapi import agora
from custom_components.wyzeapi import camera as camera_module
from custom_components.wyzeapi import lake
from custom_components.wyzeapi.camera import WyzeCamera
from custom_components.wyzeapi.const import CONF_CLIENT, DOMAIN

# XXTEA "with length" encrypt, matching xxtea-js; only builds test vectors.
_DELTA = 0x9E3779B9


def _to_uint32(data, include_length):
    n = (len(data) + 3) >> 2
    v = [0] * (n + 1) if include_length else [0] * max(n, 1)
    if include_length:
        v[n] = len(data)
    for i, b in enumerate(data):
        v[i >> 2] |= b << ((i & 3) << 3)
    return v


def xxtea_encrypt(data: bytes, key: bytes) -> bytes:
    key = key.ljust(16, b"\x00")
    v = _to_uint32(data, True)
    k = _to_uint32(key, False)
    n = len(v)
    last = n - 1
    z = v[last]
    s = 0
    for _ in range(6 + 52 // n):
        s = (s + _DELTA) & 0xFFFFFFFF
        e = (s >> 2) & 3
        for p in range(last):
            y = v[p + 1]
            v[p] = (v[p] + lake._mx(s, y, z, p, e, k)) & 0xFFFFFFFF
            z = v[p]
        y = v[0]
        v[last] = (v[last] + lake._mx(s, y, z, last, e, k)) & 0xFFFFFFFF
        z = v[last]
    return b"".join(x.to_bytes(4, "little") for x in v)


def _b64_encrypt(text: str, key: str) -> str:
    return base64.b64encode(xxtea_encrypt(text.encode(), key.encode())).decode()


# A JWT-shaped token: the wakeup reads the user_id claim from it.
_CLAIMS = base64.urlsafe_b64encode(json.dumps({"user_id": "user-1"}).encode())
TOKEN = "header." + _CLAIMS.decode().rstrip("=") + ".signature-longer-than-16"
PLAIN_KEY = "0123456789abcdef0123456789abcdef"
PLAIN_SALT = base64.b64encode(bytes(range(32))).decode()


@pytest.mark.parametrize("text", ["x", "secret-key", PLAIN_KEY, PLAIN_SALT])
def test_xxtea_round_trip(text):
    assert lake.xxtea_decrypt_b64(_b64_encrypt(text, TOKEN), TOKEN) == text


def test_xxtea_wrong_key_raises():
    with pytest.raises(UnknownApiError):
        lake.xxtea_decrypt_b64(_b64_encrypt(PLAIN_KEY, TOKEN), "another-token-123")


def _service(streams_response=None):
    """CameraService stand-in that answers the three my.wyze.com endpoints."""
    if streams_response is None:
        streams_response = {
            "code": "1",
            "data": [
                {
                    "property": {
                        "iot-device::iot-state": 1,
                        "iot-device::iot-power": 1,
                    },
                    "provider": "lake",
                    "params": {
                        "channel": "HL_PAN4_TEST-chan",
                        "protocol": 3,
                        "encryption_mode": 7,
                        "encryption_key": _b64_encrypt(PLAIN_KEY, TOKEN),
                        "encryption_salt": _b64_encrypt(PLAIN_SALT, TOKEN),
                    },
                }
            ],
        }

    async def post(url, json, headers):
        if url.endswith("/camera/get-streams"):
            return streams_response
        if url.endswith("/wcsa/create-connection"):
            return {
                "code": "1",
                "data": {
                    "app_id": "agora-app",
                    "uid": json["uid"],
                    "device_uid": 1,
                    "rtc_token": "rtc-token",
                    "p2p_mode": True,
                },
            }
        if url.endswith("/device/wakeup"):
            return {"code": "1", "data": {}}
        raise AssertionError(url)

    auth = SimpleNamespace(
        refresh_if_should=AsyncMock(),
        require_token=Mock(return_value=SimpleNamespace(access_token=TOKEN)),
        post=AsyncMock(side_effect=post),
    )
    return SimpleNamespace(_auth_lib=auth)


def _device(model="HL_PAN4"):
    return SimpleNamespace(
        mac=f"{model}_TEST",
        nickname="Cam Pan",
        product_model=model,
        available=True,
        on=True,
    )


def _urls(service):
    return [c.args[0].rsplit("/v4/", 1)[1] for c in service._auth_lib.post.call_args_list]


@pytest.mark.asyncio
async def test_pan_v4_credentials_follow_web_app_flow():
    service = _service()

    info = await lake.async_get_lake_stream_info(service, _device())

    # my.wyze.com sends no wakeup for the wired Pan v4.
    assert _urls(service) == ["camera/get-streams", "wcsa/create-connection"]
    streams, connection = service._auth_lib.post.call_args_list
    device = streams.kwargs["json"]["device_list"][0]
    assert device["provider"] == "lake"
    assert device["device_model"] == "HL_PAN4"
    sent = connection.kwargs["json"]
    assert {k: sent[k] for k in ("mode", "expire_time", "resolution")} == {
        "mode": 3,
        "expire_time": 3600,
        "resolution": 2,
    }
    assert connection.kwargs["headers"]["signature2"]
    assert info == {
        "provider": "lake",
        "app_id": "agora-app",
        "channel": "HL_PAN4_TEST-chan",
        "token": "rtc-token",
        "uid": sent["uid"],
        "encryption_mode": 7,
        "encryption_key": PLAIN_KEY,
        "encryption_salt": PLAIN_SALT,
        "user_id": "user-1",
    }


@pytest.mark.asyncio
async def test_battery_lake_camera_is_woken_first():
    service = _service()

    await lake.async_get_lake_stream_info(service, _device("ME_WCO3"))

    assert _urls(service) == [
        "camera/get-streams",
        "device/wakeup",
        "wcsa/create-connection",
    ]
    wakeup = service._auth_lib.post.call_args_list[1].kwargs["json"]
    assert wakeup["params"]["user_id"] == "user-1"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "prop",
    [
        {"iot-device::iot-state": 0, "iot-device::iot-power": 1},
        {"iot-device::iot-state": 1, "iot-device::iot-power": 0},
    ],
)
async def test_offline_or_off_camera_raises(prop):
    service = _service(
        {"code": "1", "data": [{"property": prop, "provider": "lake", "params": {}}]}
    )
    with pytest.raises(UnknownApiError):
        await lake.async_get_lake_stream_info(service, _device())
    assert _urls(service) == ["camera/get-streams"]


@pytest.mark.asyncio
async def test_non_agora_response_raises():
    service = _service(
        {
            "code": "1",
            "data": [
                {
                    "property": {"iot-device::iot-state": 1},
                    "provider": "webrtc",
                    "params": {"signaling_url": "wss://example.invalid"},
                }
            ],
        }
    )
    with pytest.raises(UnknownApiError):
        await lake.async_get_lake_stream_info(service, _device())


def test_pan_v4_does_not_offer_builtin_stream():
    entity = WyzeCamera(Mock(), _device("HL_PAN4"))
    assert entity.is_lake
    assert not entity.supported_features & CameraEntityFeature.STREAM


def test_kinesis_camera_still_offers_builtin_stream():
    entity = WyzeCamera(Mock(), _device("WYZE_CAKP2JFUS"))
    assert not entity.is_lake
    assert entity.supported_features & CameraEntityFeature.STREAM


@pytest.mark.asyncio
async def test_entity_returns_credentials():
    service = _service()
    entity = WyzeCamera(service, _device())
    info = await entity.async_agora_stream_info()
    assert info["provider"] == "lake"


def _conn():
    return Mock(send_result=Mock(), send_error=Mock())


@pytest.mark.asyncio
async def test_ws_sends_credentials_for_agora_camera():
    entity = Mock(async_agora_stream_info=AsyncMock(return_value={"provider": "lake"}))
    hass = Mock(data={"wyzeapi": {agora.LAKE_ENTITIES: {"camera.cam_pan_v4": entity}}})
    conn = _conn()

    await agora.handle_agora_stream_info(
        hass, conn, {"id": 5, "entity_id": "camera.cam_pan_v4"}
    )

    conn.send_result.assert_called_once_with(5, {"provider": "lake"})
    conn.send_error.assert_not_called()


@pytest.mark.asyncio
async def test_ws_rejects_other_entities():
    hass = Mock(data={})
    conn = _conn()

    await agora.handle_agora_stream_info(
        hass, conn, {"id": 6, "entity_id": "camera.front_door"}
    )

    assert conn.send_error.call_args.args[:2] == (6, "not_found")
    conn.send_result.assert_not_called()


@pytest.mark.asyncio
async def test_ws_reports_failures():
    entity = Mock(async_agora_stream_info=AsyncMock(side_effect=RuntimeError("boom")))
    hass = Mock(data={"wyzeapi": {agora.LAKE_ENTITIES: {"camera.cam_pan_v4": entity}}})
    conn = _conn()

    await agora.handle_agora_stream_info(
        hass, conn, {"id": 7, "entity_id": "camera.cam_pan_v4"}
    )

    assert conn.send_error.call_args.args[:2] == (7, "stream_info_failed")


@pytest.mark.asyncio
async def test_setup_skips_webrtc_prefetch_for_agora_camera():
    devices = [_device("HL_PAN4"), _device("WYZE_CAKP2JFUS")]
    service = SimpleNamespace(
        get_cameras=AsyncMock(return_value=devices),
        update=AsyncMock(side_effect=lambda device: device),
        get_stream_info=AsyncMock(
            return_value={"signaling_url": "wss://example.invalid", "ice_servers": []}
        ),
    )
    service_future: asyncio.Future = asyncio.Future()
    service_future.set_result(service)
    client = SimpleNamespace(camera_service=service_future)
    hass = SimpleNamespace(data={DOMAIN: {"entry-id": {CONF_CLIENT: client}}})
    async_add_entities = Mock()

    await camera_module.async_setup_entry(
        hass, SimpleNamespace(entry_id="entry-id"), async_add_entities
    )

    entities, _ = async_add_entities.call_args.args
    assert [entity.is_lake for entity in entities] == [True, False]
    service.get_stream_info.assert_awaited_once_with(devices[1])


def test_parse_waypoints_orders_by_index():
    entries = [
        {"index": 1, "coordinate_point": "300,200", "img_url": "https://img.invalid/b"},
        {"index": 0, "coordinate_point": "100,200"},
        {"horizontal": "500", "vertical": 400, "index": 2},
        {"coordinate_point": ""},
        "junk",
    ]
    assert lake._parse_waypoints(entries) == [
        {"name": "Waypoint 1", "horizontal": 100, "vertical": 200},
        {"name": "Waypoint 2", "horizontal": 300, "vertical": 200},
        {"name": "Waypoint 3", "horizontal": 500, "vertical": 400},
    ]
    assert lake._parse_waypoints(None) == []


def _waypoint_service(post):
    auth = SimpleNamespace(
        refresh_if_should=AsyncMock(),
        require_token=lambda: SimpleNamespace(access_token="token"),
        post=post,
    )
    return SimpleNamespace(_auth_lib=auth)


@pytest.mark.asyncio
async def test_waypoints_fall_back_to_signed_request():
    calls = []

    async def post(url, json=None, headers=None):
        calls.append((url, headers is not None, json["device_mac"]))
        if headers is None:
            return {"code": "1001", "msg": "unsupported"}
        return {"code": "1", "data": {"waypoint_list": [{"index": 0, "coordinate_point": "100,200"}]}}

    camera = SimpleNamespace(mac="HL_PAN4_TEST", product_model="HL_PAN4")
    result = await lake.async_get_waypoints(_waypoint_service(post), camera)

    assert result == [{"name": "Waypoint 1", "horizontal": 100, "vertical": 200}]
    assert [signed for _url, signed, _mac in calls] == [False, True]
    assert all(url == lake.WAYPOINT_LIST_URL and mac == "HL_PAN4_TEST" for url, _s, mac in calls)


@pytest.mark.asyncio
async def test_waypoints_raise_when_wyze_refuses():
    async def post(url, json=None, headers=None):
        return {"code": "1001", "msg": "unsupported"}

    camera = SimpleNamespace(mac="HL_PAN4_TEST", product_model="HL_PAN4")
    with pytest.raises(UnknownApiError):
        await lake.async_get_waypoints(_waypoint_service(post), camera)


@pytest.mark.asyncio
async def test_waypoints_websocket_handler():
    entity = Mock(async_agora_waypoints=AsyncMock(return_value=[{"name": "Waypoint 1", "horizontal": 1, "vertical": 2}]))
    hass = Mock(data={DOMAIN: {agora.LAKE_ENTITIES: {"camera.pan": entity}}})
    connection = Mock()

    await agora.handle_agora_waypoints(hass, connection, {"id": 7, "entity_id": "camera.pan"})
    connection.send_result.assert_called_once_with(
        7, {"waypoints": [{"name": "Waypoint 1", "horizontal": 1, "vertical": 2}]}
    )

    await agora.handle_agora_waypoints(hass, connection, {"id": 8, "entity_id": "camera.other"})
    assert connection.send_error.call_args.args[:2] == (8, "not_found")
