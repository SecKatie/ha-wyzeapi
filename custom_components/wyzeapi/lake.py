"""Agora ("lake") live-view credentials for Wyze cameras that stream via Agora.

Some Wyze cameras (Cam Pan v4, Solar Cam Pan) never join the AWS Kinesis
signaling channel that the "webrtc" provider hands out, so a WebRTC offer to
them is never answered. The Wyze app and my.wyze.com stream these cameras over
Agora RTC instead. The request flow mirrors my.wyze.com:

1. ``app/v4/camera/get-streams`` with provider ``lake``: returns the Agora
   channel plus an XXTEA-encrypted stream key and salt.
2. ``app/v4/device/wakeup`` (battery models only).
3. ``app/v4/wcsa/create-connection``: returns the Agora app id, RTC token and
   uid for this viewer.

The browser card (frontend/wyze-agora-card.js) joins the channel with these.
Adapted from SecKatie/wyzeapy#336 and SecKatie/ha-wyzeapi#917.
"""

from __future__ import annotations

import base64
import json
import logging
import random
import time
from typing import Any

from wyzeapy.const import (
    APP_NAME,
    APP_VER,
    APP_VERSION,
    PHONE_ID,
    PHONE_SYSTEM_TYPE,
    SC,
    SV,
    WEB_APP_ID,
    WEB_APP_INFO,
)
from wyzeapy.crypto import web_create_signature
from wyzeapy.exceptions import UnknownApiError
from wyzeapy.utils import check_for_errors_standard

_LOGGER = logging.getLogger(__name__)

WYZE_APP_API = "https://app.wyzecam.com/app/v4"

# Cameras that livestream via Agora instead of Kinesis WebRTC.
LAKE_API_MODELS = [
    "HL_PAN4",  # Wyze Cam Pan v4 (verified against the Wyze app and my.wyze.com)
    "ME_WCO3",  # Wyze Solar Cam Pan (verified in SecKatie/wyzeapy#336)
]

# Battery models must be woken before they join the Agora channel. The web app
# sends no wakeup for the wired Pan v4.
LAKE_WAKEUP_MODELS = ["ME_WCO3"]

_XXTEA_DELTA = 0x9E3779B9


def _to_uint32_list(data: bytes) -> list[int]:
    result = [0] * ((len(data) + 3) >> 2)
    for i, byte in enumerate(data):
        result[i >> 2] |= byte << ((i & 3) << 3)
    return result


def _mx(s: int, y: int, z: int, p: int, e: int, k: list[int]) -> int:
    return (
        (((z >> 5) ^ (y << 2)) + ((y >> 3) ^ (z << 4)))
        ^ ((s ^ y) + (k[(p & 3) ^ e] ^ z))
    ) & 0xFFFFFFFF


def xxtea_decrypt(data: bytes, key: bytes) -> bytes | None:
    """Decrypt XXTEA as the xxtea-js library does (plaintext length in last word).

    Returns None when the result does not decode to a valid length, which is
    what a wrong key produces.
    """
    if len(data) < 8 or len(data) % 4:
        return None
    key = key.ljust(16, b"\x00")
    v = _to_uint32_list(data)
    k = _to_uint32_list(key)
    n = len(v)
    last = n - 1
    y = v[0]
    s = (_XXTEA_DELTA * (6 + 52 // n)) & 0xFFFFFFFF
    while s:
        e = (s >> 2) & 3
        for p in range(last, 0, -1):
            z = v[p - 1]
            v[p] = (v[p] - _mx(s, y, z, p, e, k)) & 0xFFFFFFFF
            y = v[p]
        z = v[last]
        v[0] = (v[0] - _mx(s, y, z, 0, e, k)) & 0xFFFFFFFF
        y = v[0]
        s = (s - _XXTEA_DELTA) & 0xFFFFFFFF
    length = v[-1]
    max_length = (n << 2) - 4
    if length < max_length - 3 or length > max_length:
        return None
    return bytes((v[i >> 2] >> ((i & 3) << 3)) & 0xFF for i in range(length))


def xxtea_decrypt_b64(value: str, key: str) -> str:
    """Decrypt a base64 XXTEA string, as my.wyze.com's decryptFromBase64ToStr."""
    decrypted = xxtea_decrypt(base64.b64decode(value), key.encode())
    if decrypted is None:
        raise UnknownApiError("Could not decrypt the Agora stream key")
    return decrypted.decode()


def _user_id_from_token(access_token: str) -> str | None:
    """Read the account user_id claim from the JWT access token, if present."""
    try:
        claims = access_token.split(".")[1]
        claims += "=" * (-len(claims) % 4)
        return json.loads(base64.urlsafe_b64decode(claims))["user_id"]
    except (IndexError, KeyError, TypeError, ValueError):
        return None


async def _post(service: Any, path: str, payload: dict) -> dict:
    """POST to the my.wyze.com app API with the web app's signed headers."""
    auth = service._auth_lib
    await auth.refresh_if_should()
    access_token = auth.require_token().access_token
    headers = {
        "Accept-Encoding": "gzip",
        "appId": WEB_APP_ID,
        "appInfo": WEB_APP_INFO,
        "access_token": access_token,
        "Authorization": access_token,
        "signature2": web_create_signature(json.dumps(payload), access_token),
        "requestid": str(time.time() % 100000),
    }
    response = await auth.post(f"{WYZE_APP_API}/{path}", json=payload, headers=headers)
    check_for_errors_standard(service, response)
    return response


async def async_get_lake_stream_info(service: Any, camera: Any) -> dict:
    """Return the Agora credentials the card needs to join the camera's stream."""
    rtc_client_uid = random.randint(10000, 999999)

    streams = await _post(
        service,
        "camera/get-streams",
        {
            "device_list": [
                {
                    "device_id": camera.mac,
                    "device_model": camera.product_model,
                    "provider": "lake",
                    "parameters": {"use_trickle": True},
                }
            ],
            "nonce": str(int(time.time() * 1000)),
        },
    )
    data = streams.get("data")
    if not isinstance(data, list) or len(data) != 1:
        raise UnknownApiError("Unexpected response from get-streams")
    stream = data[0]
    properties = stream.get("property", {})
    if properties.get("iot-device::iot-state") != 1:
        raise UnknownApiError("Camera is offline")
    if properties.get("iot-device::iot-power", 1) != 1:
        raise UnknownApiError("Camera is turned off")
    if stream.get("provider") != "lake" or "channel" not in stream.get("params", {}):
        raise UnknownApiError("Wyze did not return an Agora stream for this camera")
    params = stream["params"]

    access_token = service._auth_lib.require_token().access_token
    user_id = _user_id_from_token(access_token)
    if camera.product_model in LAKE_WAKEUP_MODELS:
        await _post(
            service,
            "device/wakeup",
            {
                "nonce": int(time.time() * 1000),
                "device_id": camera.mac,
                "device_model": camera.product_model,
                "params": {
                    "mode": 3,
                    "user_id": user_id,
                    "rtc_client_uid": rtc_client_uid,
                },
            },
        )

    connection = await _post(
        service,
        "wcsa/create-connection",
        {
            "nonce": int(time.time() * 1000),
            "device_id": camera.mac,
            "device_model": camera.product_model,
            "mode": 3,
            "uid": rtc_client_uid,
            "expire_time": 3600,
            "resolution": 2,
        },
    )
    conn = connection.get("data") or {}
    if not conn.get("app_id") or not conn.get("rtc_token"):
        raise UnknownApiError("Unexpected response from create-connection")

    info = {
        "provider": "lake",
        "app_id": conn["app_id"],
        "channel": params["channel"],
        "token": conn["rtc_token"],
        "uid": conn.get("uid", rtc_client_uid),
        "encryption_mode": params.get("encryption_mode"),
        "encryption_key": None,
        "encryption_salt": None,
        # The camera drops its stream unless the viewer proves which account
        # it belongs to over Agora's data stream (sight-safe::check-user).
        "user_id": user_id,
    }
    if params.get("encryption_key") and params.get("encryption_salt"):
        info["encryption_key"] = xxtea_decrypt_b64(
            params["encryption_key"], access_token
        )
        info["encryption_salt"] = xxtea_decrypt_b64(
            params["encryption_salt"], access_token
        )
    return info


WAYPOINT_LIST_URL = "https://app.wyzecam.com/app/v2/waypoint/get_list"


def _parse_waypoints(entries: Any) -> list[dict]:
    """Turn the waypoint_list from Wyze into [{name, horizontal, vertical}].

    The Wyze app saves a waypoint with its pan (horizontal) and tilt
    (vertical) position; accept the position as separate fields or as a
    "horizontal,vertical" coordinate_point.
    """
    if not isinstance(entries, list):
        return []
    points: list[tuple[int, int, int]] = []
    for order, entry in enumerate(entries):
        if not isinstance(entry, dict):
            continue
        horizontal = entry.get("horizontal")
        vertical = entry.get("vertical")
        point = entry.get("coordinate_point")
        if isinstance(point, dict):
            horizontal = point.get("horizontal", point.get("x", horizontal))
            vertical = point.get("vertical", point.get("y", vertical))
        elif isinstance(point, str) and "," in point:
            parts = point.split(",")
            horizontal, vertical = parts[0], parts[1]
        try:
            horizontal, vertical = int(float(horizontal)), int(float(vertical))
        except (TypeError, ValueError):
            continue
        try:
            index = int(entry.get("index", order))
        except (TypeError, ValueError):
            index = order
        points.append((index, horizontal, vertical))
    points.sort()
    return [
        {"name": f"Waypoint {n}", "horizontal": h, "vertical": v}
        for n, (_index, h, v) in enumerate(points, start=1)
    ]


def _describe(entries: Any) -> str:
    """Field names and positions only; entries also carry signed image links."""
    if not isinstance(entries, list):
        return repr(type(entries).__name__)
    return "; ".join(
        ", ".join(
            f"{k}={v!r}" if k in ("index", "coordinate_point", "horizontal", "vertical", "is_home") else k
            for k, v in entry.items()
        )
        if isinstance(entry, dict)
        else type(entry).__name__
        for entry in entries
    )


async def async_get_waypoints(service: Any, camera: Any) -> list[dict]:
    """Return the waypoints saved in the Wyze app for a pan camera.

    The Wyze app reads them from app/v2/waypoint/get_list. Try the app's
    standard request first, then the web app's signed one.
    """
    auth = service._auth_lib
    await auth.refresh_if_should()
    access_token = auth.require_token().access_token
    payload = {
        "phone_system_type": PHONE_SYSTEM_TYPE,
        "app_version": APP_VERSION,
        "app_ver": APP_VER,
        "sc": SC,
        "sv": SV,
        "ts": int(time.time()),
        "nonce": str(int(time.time() * 1000)),
        "access_token": access_token,
        "phone_id": PHONE_ID,
        "app_name": APP_NAME,
        "device_mac": camera.mac,
        "device_model": camera.product_model,
    }
    attempts = (
        ("app", None),
        (
            "web",
            {
                "appId": WEB_APP_ID,
                "appInfo": WEB_APP_INFO,
                "access_token": access_token,
                "Authorization": access_token,
                "signature2": web_create_signature(json.dumps(payload), access_token),
            },
        ),
    )
    last_error: Exception | None = None
    for label, headers in attempts:
        try:
            if headers is None:
                response = await auth.post(WAYPOINT_LIST_URL, json=payload)
            else:
                response = await auth.post(
                    WAYPOINT_LIST_URL, json=payload, headers=headers
                )
            check_for_errors_standard(service, response)
        except Exception as err:  # noqa: BLE001 - try the next request style
            _LOGGER.debug(
                "Waypoint list (%s request) for %s failed: %s", label, camera.mac, err
            )
            last_error = err
            continue
        data = response.get("data") if isinstance(response, dict) else None
        entries = data.get("waypoint_list") if isinstance(data, dict) else None
        _LOGGER.debug(
            "Waypoint list (%s request) for %s: data keys %s, entries [%s]",
            label,
            camera.mac,
            sorted(data) if isinstance(data, dict) else type(data).__name__,
            _describe(entries),
        )
        return _parse_waypoints(entries)
    raise UnknownApiError(f"Could not read waypoints: {last_error}")
