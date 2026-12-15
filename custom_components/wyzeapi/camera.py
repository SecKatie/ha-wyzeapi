"""Wyze Camera integration for Home Assistant."""

import base64
import json
import asyncio
from dataclasses import asdict
from datetime import datetime, timedelta
from collections.abc import Callable
from typing import Any
import logging
import uuid
import re
from time import monotonic

from homeassistant.config_entries import ConfigEntry
from homeassistant.components.camera import Camera as CameraEntity, CameraEntityFeature
from homeassistant.components.camera.webrtc import (
    WebRTCClientConfiguration,
    WebRTCSendMessage,
    WebRTCAnswer,
    WebRTCCandidate,
)
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.util.ssl import get_default_context
from propcache.api import cached_property
from webrtc_models import RTCConfiguration, RTCIceCandidateInit, RTCIceServer
from websockets.asyncio.client import connect as websocket_connect
from wyzeapy import Wyzeapy, CameraService
from wyzeapy.services.camera_service import Camera, DEVICEMGMT_API_MODELS

from .agora import lake_entities
from .const import CAMERA_UPDATED, CAMERAS_WITH_BATTERIES, CONF_CLIENT, DOMAIN
from .lake import LAKE_API_MODELS, async_get_lake_stream_info, async_get_waypoints
from .token_manager import token_exception_handler

_LOGGER = logging.getLogger(__name__)

# Kinesis TURN credentials expire after five minutes. HA's client-config
# callback is synchronous, so it can only hand out what is already cached.
# Each call to get_stream_info is a Wyze API call, so only keep the cache warm
# for a while after someone views the camera; otherwise fetch on demand.
_WEBRTC_REFRESH_INTERVAL = timedelta(seconds=60)
_WEBRTC_CONFIG_MAX_AGE = 180
_WEBRTC_REFRESH_AFTER = 120
_WEBRTC_KEEP_WARM = 600


def strip_h264_mode0(sdp: str) -> str:
    """Remove H.264 payload types that use packetization-mode=0 from an offer.

    Battery cameras pick the mode-0 payload type when the browser offers one,
    then send FU-A fragmented NAL units anyway. The browser's mode-0
    depacketiser drops those, so the stream arrives and nothing decodes:
    measured 1,757,262 bytes over 1,626 packets for framesDecoded=1, against
    189 frames from a camera that answered mode 1. Offering only mode 1 leaves
    the camera the payload type the browser can actually depacketise, at the
    same profile.
    """
    video = "".join(re.findall(r"^m=video [\s\S]*?(?=^m=|\Z)", sdp, re.MULTILINE))
    mode0 = set(re.findall(r"a=fmtp:(\d+) [^\r\n]*packetization-mode=0", video))
    # Keep the offer as is unless a mode 1 payload type is left for the camera.
    if not mode0 or "packetization-mode=1" not in video:
        return sdp

    # An rtx payload type is only useful while the type it repairs survives.
    for rtx, apt in re.findall(r"a=fmtp:(\d+) apt=(\d+)", video):
        if apt in mode0:
            mode0.add(rtx)

    # Payload type numbers are per media section, so only touch video.
    kept_lines = []
    in_video = False
    for line in sdp.splitlines(keepends=True):
        stripped = line.rstrip("\r\n")
        if stripped.startswith("m="):
            in_video = stripped.startswith("m=video ")
            if in_video:
                parts = stripped.split(" ")
                head, payloads = parts[:3], parts[3:]
                ending = line[len(stripped) :]
                kept = [p for p in payloads if p not in mode0]
                line = " ".join(head + kept) + ending
        elif in_video:
            match = re.match(r"a=(?:rtpmap|fmtp|rtcp-fb):(\d+)[ :]", stripped)
            if match and match.group(1) in mode0:
                continue
        kept_lines.append(line)

    _LOGGER.debug("Stripped packetization-mode=0 payload types %s", sorted(mode0))
    return "".join(kept_lines)


@token_exception_handler
async def async_setup_entry(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    async_add_entities: Callable[[list[Any], bool], None],
) -> None:
    """This function sets up the config entry.

    :param hass: The Home Assistant Instance
    :param config_entry: The current config entry
    :param async_add_entities: This function adds entities to the config entry
    :return:
    """

    _LOGGER.debug("Creating new Wyze camera component")
    client: Wyzeapy = hass.data[DOMAIN][config_entry.entry_id][CONF_CLIENT]
    camera_service = await client.camera_service
    camera_devices = await camera_service.get_cameras()

    # Create a camera entity for each camera device
    cameras = []
    for device in camera_devices:
        # Refresh the device's state (power, availability, motion, events)
        try:
            device = await camera_service.update(device)
        except Exception as e:
            # One camera that cannot be updated (offline, or deleted from the
            # account but still in the cached device list, which answers 3005
            # "unauthorized operation") must not take down the whole platform.
            # Keep the un-updated device so its entity still exists.
            # AccessTokenError lands here too: wyzeapy marks the token expired
            # and refreshes it on the next call, so it is not a login failure.
            _LOGGER.warning(
                "Error updating camera %s during setup, adding it without "
                "updated properties: %r",
                device.nickname,
                e,
            )
        cameras.extend([WyzeCamera(camera_service, device)])

    for camera in cameras:
        if camera.is_lake:
            # Agora cameras get credentials on demand from the card; there is
            # no WebRTC config to pre-seed.
            continue
        # Pre-seed the ICE server config by fetching it during setup, so the frontend can collect ICE servers before the offer
        try:
            await camera.config_fetch()
        except Exception as e:
            # Don't block startup if the config fetch fails, but log the error
            _LOGGER.warning(
                "Error fetching WebRTC session configuration for camera %s: %s",
                camera.name,
                e,
            )

    _LOGGER.debug("Wyze camera component setup complete")
    async_add_entities(cameras, True)


class WyzeCamera(CameraEntity):
    """Representation of a Wyze Camera."""

    def __init__(self, camera_service: CameraService, camera: Camera):
        """Initialize the camera."""
        super().__init__()
        self._camera_service = camera_service
        self._camera = camera
        self.name = camera.nickname
        self._attr_unique_id = camera.mac
        self.brand = "Wyze"
        self.model = camera.product_model
        # Agora ("lake") cameras never answer HA's WebRTC offer; they play in
        # the wyze-agora-card instead, so only offer STREAM to the others.
        self.is_lake = camera.product_model in LAKE_API_MODELS
        self.supported_features = (
            CameraEntityFeature(0) if self.is_lake else CameraEntityFeature.STREAM
        )
        self._webrtc_provider = None
        self.sessions: dict[str, WyzeCameraWebRTCSession] = {}
        self._pending_candidates: dict[str, list[RTCIceCandidateInit]] = {}
        self._cached_config: dict | None = None
        self._cached_config_at: float | None = None
        self._last_viewed_at: float | None = None
        self._config_lock = asyncio.Lock()
        self._config_task: asyncio.Task | None = None
        # Last still image fetched, so an expired Wyze link never blanks it.
        self._still_url: str | None = None
        self._still_image: bytes | None = None

    async def config_fetch(self) -> dict:
        """Refresh the cache atomically; a failed fetch must not renew its age."""
        async with self._config_lock:
            async with asyncio.timeout(20):
                config = await self._camera_service.get_stream_info(self._camera)
            self._cached_config = config
            self._cached_config_at = monotonic()
        _LOGGER.debug("Refreshed WebRTC configuration for camera %s", self.name)
        return config

    async def async_agora_stream_info(self) -> dict:
        """Return fresh Agora credentials for the wyze-agora-card."""
        if not self.is_lake:
            raise HomeAssistantError(f"{self.name} does not stream via Agora")
        async with asyncio.timeout(20):
            info = await async_get_lake_stream_info(
                self._camera_service, self._camera
            )
        _LOGGER.debug("Fetched Agora stream credentials for camera %s", self.name)
        return info

    async def async_agora_waypoints(self) -> list[dict]:
        """Return the waypoints saved in the Wyze app for this camera."""
        if not self.is_lake:
            raise HomeAssistantError(f"{self.name} does not stream via Agora")
        async with asyncio.timeout(20):
            return await async_get_waypoints(self._camera_service, self._camera)

    async def _async_refresh_webrtc_config(self) -> None:
        """Keep short-lived relay credentials ready for the synchronous callback."""
        if not self.available or not self.is_on or self._config_lock.locked():
            return
        try:
            await self.config_fetch()
        except Exception as err:
            # Do not log credentials, signed URLs, or arbitrary API responses.
            _LOGGER.warning(
                "Could not refresh WebRTC credentials for %s (%s)",
                self.name,
                type(err).__name__,
            )

    @callback
    def _async_webrtc_refresh_tick(self, _now: datetime | None = None) -> None:
        """Keep credentials warm only while someone is likely to view the camera."""
        now = monotonic()
        if self._last_viewed_at is None or now - self._last_viewed_at >= (
            _WEBRTC_KEEP_WARM
        ):
            return
        if (
            self._cached_config_at is not None
            and now - self._cached_config_at < _WEBRTC_REFRESH_AFTER
        ):
            return
        self._async_schedule_webrtc_config_refresh()

    @callback
    def _async_schedule_webrtc_config_refresh(
        self, _now: datetime | None = None
    ) -> None:
        """Track both periodic and on-demand refreshes for deduplication and unload."""
        if self._config_task is None or self._config_task.done():
            self._config_task = self.hass.async_create_task(
                self._async_refresh_webrtc_config()
            )

    @property
    def device_info(self) -> DeviceInfo | None:
        """Return the device info."""
        return DeviceInfo(
            identifiers={(DOMAIN, self._camera.mac)},
            name=self._camera.nickname,
            manufacturer="WyzeLabs",
            model=self._camera.product_model,
        )

    @property
    def available(self) -> bool:
        """Return if the camera is available."""
        return self._camera.available

    @cached_property
    def is_streaming(self) -> bool:
        """Return True if the camera is currently streaming."""
        return self._camera.on

    @callback
    def handle_camera_update(self, camera: Camera) -> None:
        """Update the camera whenever there is an update."""
        self._camera = camera
        self.async_write_ha_state()

    async def async_added_to_hass(self) -> None:
        """Listen for camera updates."""
        if self.is_lake:
            entities = lake_entities(self.hass)
            entities[self.entity_id] = self
            self.async_on_remove(lambda: entities.pop(self.entity_id, None))
            self.async_on_remove(
                async_dispatcher_connect(
                    self.hass,
                    f"{CAMERA_UPDATED}-{self._camera.mac}",
                    self.handle_camera_update,
                )
            )
            return
        self.async_on_remove(
            async_dispatcher_connect(
                self.hass,
                f"{CAMERA_UPDATED}-{self._camera.mac}",
                self.handle_camera_update,
            )
        )
        self.async_on_remove(
            async_track_time_interval(
                self.hass,
                self._async_webrtc_refresh_tick,
                _WEBRTC_REFRESH_INTERVAL,
            )
        )

    async def async_will_remove_from_hass(self) -> None:
        """Cancel any credential refresh when this entity is unloaded."""
        if self._config_task is not None and not self._config_task.done():
            self._config_task.cancel()
            await asyncio.gather(self._config_task, return_exceptions=True)

    @property
    def is_on(self) -> bool:
        """Return True if the camera is currently on."""
        return self._camera.on

    async def async_turn_on(self) -> None:
        """Turn the camera on."""
        await self._camera_service.turn_on(self._camera)

    async def async_turn_off(self) -> None:
        """Turn the camera off."""
        await self._camera_service.turn_off(self._camera)

    async def async_disable_motion_detection(self) -> None:
        """Disable motion detection."""
        await self._camera_service.turn_off_motion_detection(self._camera)

    async def async_enable_motion_detection(self) -> None:
        """Enable motion detection."""
        await self._camera_service.turn_on_motion_detection(self._camera)

    @property
    def motion_detection_enabled(self) -> bool | None:
        """Return True if motion detection is enabled, False if disabled, or None if unknown/not supported."""
        motion = getattr(self._camera, "motion", None)
        if isinstance(motion, bool):
            return motion
        # Some Wyze camera models / API responses don't expose motion state.
        # Return None so HA omits/marks the attribute as unknown instead of crashing.
        return None

    def _latest_still_url(self) -> str | None:
        """Newest image Wyze has for this camera: its thumbnail or last event."""
        candidates: list[tuple[int, str]] = []
        params = getattr(self._camera, "device_params", None) or {}
        thumbs = params.get("camera_thumbnails") or {}
        if thumbs.get("thumbnails_url"):
            candidates.append(
                (int(thumbs.get("thumbnails_ts") or 0), thumbs["thumbnails_url"])
            )
        event = getattr(self._camera, "last_event", None)
        for file in getattr(event, "file_list", None) or []:
            # Type 1 is the event's still image; type 2 is its video clip.
            if file.get("type") == 1 and file.get("url"):
                candidates.append((int(getattr(event, "event_ts", 0) or 0), file["url"]))
        return max(candidates)[1] if candidates else None

    async def async_camera_image(
        self, width: int | None = None, height: int | None = None
    ) -> bytes | None:
        """Return the latest still Wyze has for this camera.

        Wyze image links are not the picture itself: asked with the account's
        token, they answer with a download link that lasts a few minutes. Keep
        the last image so a link that fails does not blank the picture.
        """
        url = self._latest_still_url()
        if url is None or url == self._still_url:
            return self._still_image
        try:
            image = await self._fetch_still(url)
        except Exception as err:  # noqa: BLE001 - never break the entity
            # Log the type only; the links carry signed tokens.
            _LOGGER.debug(
                "Still image fetch for %s failed (%s)", self.name, type(err).__name__
            )
            return self._still_image
        if image is None:
            return self._still_image
        self._still_url = url
        self._still_image = image
        return image

    async def _fetch_still(self, url: str) -> bytes | None:
        """Resolve a Wyze image link to its download link, then fetch it."""
        session = async_get_clientsession(self.hass)
        token = self._camera_service._auth_lib.require_token().access_token
        headers = {"wyze-authorization": token, "client-name": "my.wyze.com"}
        async with asyncio.timeout(10):
            async with session.get(url, headers=headers) as response:
                if response.status != 200:
                    _LOGGER.debug(
                        "Still image link for %s returned HTTP %s",
                        self.name,
                        response.status,
                    )
                    return None
                if response.content_type.startswith("image/"):
                    return await response.read()
                download = await response.json(content_type=None)
            if not isinstance(download, str) or not download.startswith("https://"):
                _LOGGER.debug("Still image link for %s gave no download", self.name)
                return None
            async with session.get(download) as response:
                if response.status != 200:
                    _LOGGER.debug(
                        "Still image download for %s returned HTTP %s",
                        self.name,
                        response.status,
                    )
                    return None
                return await response.read()

    def _async_get_webrtc_client_configuration(self) -> WebRTCClientConfiguration:
        """Return the WebRTC client configuration for this camera, including ICE servers."""
        self._last_viewed_at = monotonic()
        if (
            self._cached_config is None
            or self._cached_config_at is None
            or monotonic() - self._cached_config_at >= _WEBRTC_CONFIG_MAX_AGE
        ):
            # The first view after the camera sat idle lands here. Never hand the
            # browser expired TURN credentials; fetch now and let it retry.
            self._async_schedule_webrtc_config_refresh()
            raise HomeAssistantError(
                "Wyze streaming credentials are refreshing; retry shortly"
            )

        config = self._cached_config

        ice_servers = []
        for server in config.get("ice_servers", []):
            ice_servers.append(
                RTCIceServer.from_dict(
                    {
                        "urls": server["url"],
                        "username": server["username"],
                        "credential": server["credential"],
                    }
                )
            )

        configuration = RTCConfiguration(ice_servers=ice_servers)
        return WebRTCClientConfiguration(
            configuration=configuration, data_channel="data"
        )

    async def async_handle_async_webrtc_offer(
        self, offer_sdp: str, session_id: str, send_message: WebRTCSendMessage
    ) -> None:
        """Handle an incoming WebRTC offer from the frontend."""
        _LOGGER.debug(
            "Handling WebRTC offer for camera %s with session ID %s",
            self.name,
            session_id,
        )

        # Battery cameras must be told to wake and join the KVS signaling
        # channel; without this the offer goes to a channel with no master
        # and no answer ever arrives. Mirrors the my.wyze.com client, which
        # runs the iot-device wakeup action before sending its offer. Wired
        # models share this API, but for them "wakeup" powers on a camera the
        # user turned off, so only battery cameras are woken.
        if (
            self._camera.product_model in DEVICEMGMT_API_MODELS
            and self._camera.product_model in CAMERAS_WITH_BATTERIES
        ):
            try:
                await self._camera_service.turn_on(self._camera)
                _LOGGER.debug("Sent wakeup for camera %s", self.name)
            except Exception as err:
                _LOGGER.warning("Wakeup failed for camera %s: %s", self.name, err)

        # Always fetch a truly fresh config so the signaling URL and ICE servers
        # are never stale — KVS signed URLs are single-use and short-lived.
        self._last_viewed_at = monotonic()
        config = await self.config_fetch()

        self.sessions[session_id] = WyzeCameraWebRTCSession(
            session_id, self, send_message, config
        )
        await self.sessions[session_id].send_offer(offer_sdp)

        pending = self._pending_candidates.pop(session_id, None)
        if pending:
            _LOGGER.debug(
                "Flushing %d buffered ICE candidates for camera %s session %s",
                len(pending),
                self.name,
                session_id,
            )
            for cand in pending:
                await self.sessions[session_id].send_candidate(cand)

    async def async_on_webrtc_candidate(
        self, session_id: str, candidate: RTCIceCandidateInit
    ) -> None:
        """Handle an incoming ICE candidate for a WebRTC session."""
        if session_id not in self.sessions:
            self._pending_candidates.setdefault(session_id, []).append(candidate)
            _LOGGER.debug(
                "Buffered ICE candidate for camera %s session %s (session not ready yet)",
                self.name,
                session_id,
            )
            return

        await self.sessions[session_id].send_candidate(candidate)

    def close_webrtc_session(self, session_id: str) -> None:
        """Close a WebRTC session and clean up resources."""
        _LOGGER.debug("Closing WebRTC session %s", session_id)
        self._pending_candidates.pop(session_id, None)
        if session_id in self.sessions:
            session = self.sessions[session_id]
            session.close_connection()
            del self.sessions[session_id]


class WyzeCameraWebRTCSession:
    """Represents a WebRTC session for a Wyze camera."""

    def __init__(
        self,
        session_id: str,
        camera: WyzeCamera,
        callback: WebRTCSendMessage,
        config: dict,
    ):
        self.session_id = session_id
        self.camera = camera
        self.websocket = None  # This will hold the WebSocket connection
        self.camera_service = None
        self.callback = callback
        self.close = None
        self.lock = asyncio.Lock()
        self.task = None
        self.config = config
        self.sdp_offer = None
        self.sdp_answer = None
        # Set once connect() succeeds; send_candidate waits on this instead of reconnecting
        self._connected = asyncio.Event()
        # KVS does not buffer messages for a master that has not joined yet.
        # Cameras (battery models especially) can take 10-20 s to wake and
        # join the channel, so the first offer and any trickled candidates
        # sent before that are silently dropped. We keep the serialized offer
        # and candidates and re-send them until the camera answers.
        self._offer_payload_str: str | None = None
        self._candidate_payloads: list[str] = []
        self._answered = False
        self._reoffer_task: asyncio.Task | None = None

    async def connect(self):
        """Establish the WebSocket connection to the KVS signaling URL.
        This is called lazily from send_offer() to ensure we have the latest config
        and don't connect too early before the offer is ready."""
        # The signaling_url from get_stream_info() is often *double*-percent-encoded
        # (e.g. "%253A" instead of "%3A"). We must NOT fully URL-decode it because
        # that can change SigV4 canonical encoding and make KVS reject the handshake.
        # Instead, only "undouble" percent-escapes by converting "%25xx" -> "%xx",
        # leaving "%3A", "%2F", etc. intact.
        signaling_url = self.config["signaling_url"]
        for _ in range(3):
            if "%25" not in signaling_url:
                break
            signaling_url = signaling_url.replace("%25", "%")
        self.websocket = await websocket_connect(
            signaling_url, ssl=get_default_context(), logger=_LOGGER
        )
        _LOGGER.debug(
            "WebSocket connection established for camera %s with session ID %s",
            self.camera.name,
            self.session_id,
        )
        self._connected.set()
        asyncio.create_task(self.run_loop())

    async def send_offer(self, offer_sdp: str):
        """Send an SDP offer to the Kinesis Video Streams signaling channel."""
        async with self.lock:
            if self.websocket is None:
                _LOGGER.debug("Connecting to websocket from send_offer")
                await self.connect()
        if self.websocket is None:
            raise ConnectionError("WebSocket connection not established")
        # Create an offer for Kinesis
        offer_sdp = strip_h264_mode0(offer_sdp)
        self.sdp_offer = offer_sdp
        offer = {"type": "offer", "sdp": offer_sdp}
        payload = {
            "action": "SDP_OFFER",
            "recipientClientId": "ada06f08-87f4-4e13-b699-e82db8517ae5",
            "messagePayload": base64.b64encode(
                json.dumps(offer, separators=(",", ":")).encode()
            ).decode(),
            "correlationId": str(uuid.uuid4()),
        }
        str_payload = json.dumps(payload)
        _LOGGER.debug(
            "Sending SDP offer for camera %s with session ID %s, %s",
            self.camera.name,
            self.session_id,
            str_payload,
        )
        await self.websocket.send(str_payload)
        self._offer_payload_str = str_payload
        if self._reoffer_task is None:
            self._reoffer_task = asyncio.create_task(self._reoffer_loop())

    async def _reoffer_loop(self):
        """Re-send the offer (and candidates) until the camera answers.

        The camera joins the signaling channel only after its wakeup, which
        takes 10-20 s on battery models; everything sent before that is lost.
        """
        for attempt in range(2, 12):
            await asyncio.sleep(4)
            if (
                self._answered
                or self.websocket is None
                or self._offer_payload_str is None
            ):
                return
            try:
                _LOGGER.debug(
                    "Re-sending SDP offer for camera %s session %s (attempt %d)",
                    self.camera.name,
                    self.session_id,
                    attempt,
                )
                await self.websocket.send(self._offer_payload_str)
                for cand in self._candidate_payloads:
                    await self.websocket.send(cand)
            except Exception as err:
                _LOGGER.debug(
                    "Re-offer stopped for camera %s session %s: %s",
                    self.camera.name,
                    self.session_id,
                    err,
                )
                return
        _LOGGER.warning(
            "Camera %s never answered the WebRTC offer for session %s",
            self.camera.name,
            self.session_id,
        )

    async def send_candidate(self, candidate: RTCIceCandidateInit):
        """Send an ICE candidate to the Kinesis Video Streams signaling channel."""
        # Take RTCIceCandidateInit, convert it to the format in the messagePayload above, and send it to the client using the callback
        # Wait for send_offer to establish the connection — never reconnect (KVS URLs are single-use)
        try:
            await asyncio.wait_for(self._connected.wait(), timeout=10.0)
        except asyncio.TimeoutError as exc:
            raise ConnectionError(
                "WebSocket connection not established within timeout"
            ) from exc
        if self.websocket is None:
            raise ConnectionError("WebSocket connection not established")
        candidate_dict = asdict(candidate)
        candidate_payload = {
            "candidate": candidate_dict["candidate"],
            "sdpMid": candidate_dict["sdp_mid"],
            "sdpMLineIndex": candidate_dict["sdp_m_line_index"],
            "usernameFragment": candidate_dict["user_fragment"],
        }
        match = re.search(r"ufrag (\w{4})", candidate_payload["candidate"])
        if match is not None:
            candidate_payload["usernameFragment"] = match.group(1)
        payload = {
            "action": "ICE_CANDIDATE",
            "recipientClientId": "ada06f08-87f4-4e13-b699-e82db8517ae5",
            "messagePayload": base64.b64encode(
                json.dumps(candidate_payload, separators=(",", ":")).encode()
            ).decode(),
        }
        str_payload = json.dumps(payload)
        _LOGGER.debug(
            "Sending ICE candidate for camera %s with session ID %s: %s",
            self.camera.name,
            self.session_id,
            str_payload,
        )
        await self.websocket.send(str_payload)
        self._candidate_payloads.append(str_payload)

    def close_connection(self):
        """Close the WebSocket connection to the Kinesis Video Streams signaling channel."""
        if self._reoffer_task is not None:
            self._reoffer_task.cancel()
        if self.close is not None:
            self.close()

    def force_correct_sdp_answer(self) -> None:
        """Force the sdp response to have the valid answer.

        The Kinesis WebRTC Stream responses to certain offers do not
        follow the spec defined in https://www.ietf.org/rfc/rfc3264.txt
        An offer of recvonly must be answered with sendonly or inactive.
        """
        _LOGGER.debug("Attempt to fix sdp answer...")
        if isinstance(self.sdp_answer, str) and isinstance(self.sdp_offer, str):
            sdp_kinds = ["audio", "video", "application"]
            sdp_directions = ["sendrecv", "sendonly", "recvonly", "inactive"]
            sdp_pattern = (
                "m=(?P<kind>{})(.|\n)+?a=(?P<direction>{})(\r|\n|\r\n)".format(
                    "|".join(sdp_kinds), "|".join(sdp_directions)
                )
            )

            sdp_direction_offers = re.finditer(sdp_pattern, self.sdp_offer)

            for offer in sdp_direction_offers:
                sdp_answers = re.finditer(sdp_pattern, self.sdp_answer)
                for answer in sdp_answers:
                    if (
                        offer.group("kind") == answer.group("kind")
                        and offer.group("direction") == "recvonly"
                        and answer.group("direction") == "sendrecv"
                    ):
                        correct_answer = re.sub(
                            "a=sendrecv", "a=sendonly", answer.group(0)
                        )
                        _LOGGER.debug("Replacing answer with: %s", str(correct_answer))
                        self.sdp_answer = self.sdp_answer.replace(
                            answer.group(0), correct_answer
                        )

    async def run_loop(self):
        """Listen for messages from the Kinesis Video Streams signaling channel and handle them appropriately."""
        if self.websocket is None:
            raise ConnectionError("WebSocket connection not established")

        loop = asyncio.get_running_loop()

        def close():
            if self.websocket is not None:
                return loop.create_task(self.websocket.close())
            return None

        self.close = close
        _LOGGER.debug(
            "run_loop starting for camera %s session %s",
            self.camera.name,
            self.session_id,
        )
        try:
            async for message in self.websocket:
                if len(message) == 0:
                    _LOGGER.debug(
                        "Received empty message (type=%s) for camera %s session %s",
                        type(message).__name__,
                        self.camera.name,
                        self.session_id,
                    )
                    continue
                _LOGGER.debug(
                    "Received message for camera %s with session ID %s: %s",
                    self.camera.name,
                    self.session_id,
                    message,
                )
                try:
                    data = json.loads(message)
                except json.JSONDecodeError as e:
                    _LOGGER.error(
                        "Failed to decode JSON message for camera %s with session ID %s: %s",
                        self.camera.name,
                        self.session_id,
                        e,
                    )
                    continue
                match data.get("messageType"):
                    case "ICE_CANDIDATE":
                        # Decode messagePayload (base64 JSON) → RTCIceCandidateInit → WebRTCCandidate
                        # KVS uses camelCase keys; map them to RTCIceCandidateInit's snake_case fields
                        candidate_str = base64.b64decode(
                            data["messagePayload"]
                        ).decode()
                        candidate_data = json.loads(candidate_str)
                        rtccandidate = RTCIceCandidateInit(
                            candidate=candidate_data["candidate"],
                            sdp_mid=candidate_data.get("sdpMid"),
                            sdp_m_line_index=candidate_data.get("sdpMLineIndex"),
                            user_fragment=candidate_data.get("usernameFragment"),
                        )
                        self.callback(WebRTCCandidate(candidate=rtccandidate))
                    case "SDP_ANSWER":
                        # Re-sent offers can produce more than one answer once the
                        # camera joins; forwarding a second answer would corrupt the
                        # frontend's peer connection state, so only the first counts.
                        if self._answered:
                            _LOGGER.debug(
                                "Ignoring duplicate SDP answer for camera %s session %s",
                                self.camera.name,
                                self.session_id,
                            )
                            continue
                        self._answered = True
                        # Decode messagePayload (base64 JSON with "type"/"sdp" keys) → extract sdp string
                        answer_str = base64.b64decode(data["messagePayload"]).decode()
                        try:
                            answer_obj = json.loads(answer_str)
                            sdp = answer_obj.get("sdp", answer_str)
                        except json.JSONDecodeError:
                            sdp = answer_str
                        self.sdp_answer = sdp
                        self.force_correct_sdp_answer()
                        self.callback(WebRTCAnswer(answer=self.sdp_answer))
                    case "STATUS_RESPONSE" | "GO_AWAY" | "RECONNECT_ICE_SERVER":
                        _LOGGER.debug(
                            "KVS control message '%s' for session %s: %s",
                            data.get("messageType"),
                            self.session_id,
                            data,
                        )
                    case other:
                        _LOGGER.debug(
                            "Unhandled KVS message type '%s' for session %s: %s",
                            other,
                            self.session_id,
                            data,
                        )
        except Exception as e:
            _LOGGER.error(
                "run_loop error for camera %s session %s: %s",
                self.camera.name,
                self.session_id,
                e,
                exc_info=True,
            )
        _LOGGER.debug(
            "run_loop exited for camera %s session %s",
            self.camera.name,
            self.session_id,
        )
