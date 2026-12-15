"""Serve the Agora ("lake") live-view card and the credentials it needs."""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

import voluptuous as vol
from homeassistant.components import websocket_api
from homeassistant.components.frontend import add_extra_js_url
from homeassistant.components.http import StaticPathConfig
from homeassistant.core import HomeAssistant

from .const import DOMAIN

_LOGGER = logging.getLogger(__name__)

WS_TYPE = "wyzeapi/agora_stream_info"
WS_WAYPOINTS_TYPE = "wyzeapi/agora_waypoints"
STATIC_URL = "/wyzeapi_frontend"
SDK_URL = f"{STATIC_URL}/AgoraRTC_N-4.24.0.js"
CARD_URL = f"{STATIC_URL}/wyze-agora-card.js"

# hass.data[DOMAIN] keys
LAKE_ENTITIES = "lake_entities"
_REGISTERED = "agora_frontend_registered"


def lake_entities(hass: HomeAssistant) -> dict[str, Any]:
    """Entity id -> WyzeCamera for every camera that streams via Agora."""
    return hass.data.setdefault(DOMAIN, {}).setdefault(LAKE_ENTITIES, {})


async def handle_agora_stream_info(
    hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict
) -> None:
    """Return fresh Agora credentials for one Wyze Agora camera."""
    entity_id = msg["entity_id"]
    entity = lake_entities(hass).get(entity_id)
    if entity is None:
        connection.send_error(
            msg["id"], "not_found", f"{entity_id} is not a Wyze Agora camera"
        )
        return
    try:
        info = await entity.async_agora_stream_info()
    except Exception as err:  # noqa: BLE001 - report any failure to the card
        # Never log the credentials or the API response, only the failure.
        _LOGGER.warning("Agora stream info failed for %s: %s", entity_id, err)
        connection.send_error(msg["id"], "stream_info_failed", str(err))
        return
    connection.send_result(msg["id"], info)


async def handle_agora_waypoints(
    hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict
) -> None:
    """Return the waypoints saved in the Wyze app for one Agora camera."""
    entity_id = msg["entity_id"]
    entity = lake_entities(hass).get(entity_id)
    if entity is None:
        connection.send_error(
            msg["id"], "not_found", f"{entity_id} is not a Wyze Agora camera"
        )
        return
    try:
        waypoints = await entity.async_agora_waypoints()
    except Exception as err:  # noqa: BLE001 - report any failure to the card
        _LOGGER.warning("Reading waypoints failed for %s: %s", entity_id, err)
        connection.send_error(msg["id"], "waypoints_failed", str(err))
        return
    connection.send_result(msg["id"], {"waypoints": waypoints})


@websocket_api.websocket_command(
    {vol.Required("type"): WS_WAYPOINTS_TYPE, vol.Required("entity_id"): str}
)
@websocket_api.async_response
async def _ws_agora_waypoints(
    hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict
) -> None:
    await handle_agora_waypoints(hass, connection, msg)


@websocket_api.websocket_command(
    {vol.Required("type"): WS_TYPE, vol.Required("entity_id"): str}
)
@websocket_api.async_response
async def _ws_agora_stream_info(
    hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict
) -> None:
    await handle_agora_stream_info(hass, connection, msg)


async def async_register_agora_frontend(hass: HomeAssistant) -> None:
    """Register the websocket command, static files and card once per run."""
    store = hass.data.setdefault(DOMAIN, {})
    if store.get(_REGISTERED):
        return
    store[_REGISTERED] = True
    try:
        websocket_api.async_register_command(hass, _ws_agora_stream_info)
        websocket_api.async_register_command(hass, _ws_agora_waypoints)
        await hass.http.async_register_static_paths(
            [
                # No cache headers, so a card update reaches browsers on reload.
                StaticPathConfig(
                    STATIC_URL, str(Path(__file__).parent / "frontend"), False
                )
            ]
        )
        # The card uses window.AgoraRTC, so the SDK must load first.
        add_extra_js_url(hass, SDK_URL)
        add_extra_js_url(hass, CARD_URL)
    except Exception:
        # Let a later config entry setup try again.
        store[_REGISTERED] = False
        raise
