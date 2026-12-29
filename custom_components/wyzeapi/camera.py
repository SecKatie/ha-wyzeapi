"""Wyze Camera integration for Home Assistant."""

import asyncio
import base64
from collections.abc import Callable
from contextlib import nullcontext
from dataclasses import asdict
from datetime import datetime, timedelta
import json
import logging
import re
from time import monotonic
from typing import Any
from urllib.parse import urlparse

from homeassistant.components.camera import Camera as CameraEntity, CameraEntityFeature
from homeassistant.components.camera.webrtc import (
    WebRTCAnswer,
    WebRTCCandidate,
    WebRTCClientConfiguration,
    WebRTCSendMessage,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.util.ssl import get_default_context
from propcache.api import cached_property
from webrtc_models import RTCConfiguration, RTCIceCandidateInit, RTCIceServer
from websockets.asyncio.client import connect as websocket_connect
from websockets.exceptions import InvalidStatus
from wyzeapy import CameraService, Wyzeapy
from wyzeapy.const import PHONE_ID
from wyzeapy.exceptions import LoginError
from wyzeapy.services.camera_service import Camera, DEVICEMGMT_API_MODELS

from .const import CAMERA_UPDATED, CAMERAS_WITH_BATTERIES, CONF_CLIENT, DOMAIN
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

# Keep the startup prefetch so the native dashboard can request ICE servers as
# soon as the entities are created. Device refreshes stay limited because they
# are not needed for WebRTC startup; the initial stream-info requests are
# short-lived and run together so one offline camera cannot delay its peers.
CAMERA_REFRESH_CONCURRENCY = 3
WEBRTC_OFFER_CONCURRENCY = 3
WEBRTC_OFFER_ATTEMPTS = 2
WEBRTC_OFFER_RETRY_DELAY = 0.5
CAMERA_SETUP_TIMEOUT = 15
CAMERA_INITIAL_CONFIG_TIMEOUT = 8


def _ice_candidate_type(candidate: str | None) -> str:
    """Return only the ICE candidate type, never its address or credentials."""
    if not candidate:
        return "none"
    match = re.search(r"\btyp\s+(host|srflx|prflx|relay)\b", candidate)
    return match.group(1) if match else "unknown"


def _sdp_summary(sdp: str | None) -> str:
    """Summarize an SDP answer without logging its contents."""
    if not sdp:
        return "media=none candidate_types=none"
    media: list[str] = []
    sections = re.split(r"(?=m=)", sdp)
    for section in sections:
        match = re.match(r"m=(audio|video|application)\s", section)
        if match is None:
            continue
        kind = match.group(1)
        direction_match = re.search(
            r"^a=(sendrecv|sendonly|recvonly|inactive)$",
            section,
            re.MULTILINE,
        )
        direction = direction_match.group(1) if direction_match else "unset"
        codecs = sorted(
            set(re.findall(r"^a=rtpmap:\d+\s+([^/\s]+)", section, re.MULTILINE))
        )
        media.append(f"{kind}:{direction}:{','.join(codecs) or 'none'}")

    candidate_pattern = r"\ba=candidate:[^\r\n]*?\btyp\s+(host|srflx|prflx|relay)\b"
    candidate_types = sorted(set(re.findall(candidate_pattern, sdp)))
    media_str = ";".join(media) or "none"
    candidates_str = ",".join(candidate_types) or "none"
    return f"media={media_str} candidate_types={candidates_str}"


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


async def _update_camera(
    camera_service: CameraService,
    camera: Camera,
    semaphore: asyncio.Semaphore,
) -> Camera:
    """Update one camera without preventing the other cameras from loading."""
    async with semaphore:
        try:
            return await asyncio.wait_for(
                camera_service.update(camera),
                timeout=CAMERA_SETUP_TIMEOUT,
            )
        except LoginError:
            raise
        except Exception as err:
            # One camera that cannot be updated (offline, or deleted from the
            # account but still in the cached device list, which answers 3005
            # "unauthorized operation") must not take down the whole platform.
            # AccessTokenError lands here too: wyzeapy marks the token expired
            # and refreshes it on the next call, so it is not a login failure.
            _LOGGER.warning(
                "Error updating camera %s during setup, keeping un-updated properties: %r",
                camera.nickname,
                err,
            )
            return camera


async def _prefetch_camera_config(
    camera: "WyzeCamera",
    semaphore: asyncio.Semaphore | None = None,
    timeout: float = CAMERA_SETUP_TIMEOUT,
) -> None:
    """Prefetch one camera's WebRTC config without blocking its peers."""
    async with semaphore if semaphore is not None else nullcontext():
        try:
            await asyncio.wait_for(camera.config_fetch(), timeout=timeout)
        except LoginError:
            raise
        except TimeoutError:
            _LOGGER.warning(
                "Timed out fetching WebRTC session configuration for camera %s",
                camera.name,
            )
        except Exception as err:
            # A camera can be offline while the rest of the account is healthy.
            _LOGGER.warning(
                "Error fetching WebRTC session configuration for camera %s: %s",
                camera.name,
                err,
            )


async def _prefetch_initial_camera_configs(cameras: list["WyzeCamera"]) -> None:
    """Fetch initial ICE configuration before registering camera entities."""
    await asyncio.gather(
        *(
            _prefetch_camera_config(
                camera,
                timeout=CAMERA_INITIAL_CONFIG_TIMEOUT,
            )
            for camera in cameras
        )
    )


async def _initialize_cameras(
    camera_service: CameraService,
    cameras: list["WyzeCamera"],
) -> None:
    """Refresh camera state after entity creation."""
    update_semaphore = asyncio.Semaphore(CAMERA_REFRESH_CONCURRENCY)
    try:
        updated_devices = await asyncio.gather(
            *(
                _update_camera(camera_service, camera.camera, update_semaphore)
                for camera in cameras
            )
        )
        for camera, updated_device in zip(cameras, updated_devices, strict=True):
            camera.update_camera(updated_device)
        _LOGGER.debug(
            "Wyze camera initialization completed for %d cameras",
            len(cameras),
        )
    except LoginError as err:
        _LOGGER.error(
            "Wyze camera initialization stopped because authentication failed: %s",
            err,
        )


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
    _LOGGER.debug("Wyze API returned %d cameras during setup", len(camera_devices))

    # Register entities as soon as the account's camera list is available.
    # Fetching the initial WebRTC configuration must finish before registration:
    # the native dashboard asks for ICE servers synchronously and cannot retry
    # a failed get_client_config request until the user opens the camera.
    offer_semaphore = asyncio.Semaphore(WEBRTC_OFFER_CONCURRENCY)
    cameras = [
        WyzeCamera(camera_service, device, offer_semaphore)
        for device in camera_devices
    ]
    await _prefetch_initial_camera_configs(cameras)
    async_add_entities(cameras, True)
    _LOGGER.debug("Wyze camera setup created %d camera entities", len(cameras))
    if cameras:
        hass.async_create_task(
            _initialize_cameras(camera_service, cameras),
            name=f"wyzeapi_initialize_cameras_{config_entry.entry_id}",
        )


class WyzeCamera(CameraEntity):
    """Representation of a Wyze Camera."""

    def __init__(
        self,
        camera_service: CameraService,
        camera: Camera,
        offer_semaphore: asyncio.Semaphore | None = None,
    ) -> None:
        """Initialize the camera."""
        super().__init__()
        self._camera_service = camera_service
        self._camera = camera
        self._offer_semaphore = (
            offer_semaphore
            if offer_semaphore is not None
            else asyncio.Semaphore(WEBRTC_OFFER_CONCURRENCY)
        )
        self.name = camera.nickname
        self._attr_unique_id = camera.mac
        self.brand = "Wyze"
        self.model = camera.product_model
        self.supported_features = CameraEntityFeature.STREAM
        self._webrtc_provider = None
        self.sessions: dict[str, WyzeCameraWebRTCSession] = {}
        self._pending_candidates: dict[str, list[RTCIceCandidateInit]] = {}
        self._cached_config: dict | None = None
        self._cached_config_at: float | None = None
        self._last_viewed_at: float | None = None
        self._config_lock = asyncio.Lock()
        self._config_task: asyncio.Task | None = None
        # KVS/Gwell can reject overlapping negotiations for the same camera.
        # Serialize only the offer handshake; established media sessions remain
        # independent until a new viewer replaces them.
        self._offer_lock = asyncio.Lock()

    @property
    def camera(self) -> Camera:
        """Return the underlying Wyze camera object."""
        return self._camera

    @callback
    def update_camera(self, camera: Camera) -> None:
        """Replace the underlying camera after its background refresh."""
        self._camera = camera
        self.name = camera.nickname
        self.model = camera.product_model
        self.__dict__.pop("is_streaming", None)
        if self.hass is not None and self.entity_id is not None:
            self.async_write_ha_state()

    async def config_fetch(self) -> dict:
        """Refresh the cache atomically; a failed fetch must not renew its age."""
        async with self._config_lock:
            async with asyncio.timeout(20):
                config = await self._camera_service.get_stream_info(self._camera)
            self._cached_config = config
            self._cached_config_at = monotonic()
        _LOGGER.debug("Refreshed WebRTC configuration for camera %s", self.name)
        return config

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
        self.__dict__.pop("is_streaming", None)
        self.async_write_ha_state()

    async def async_added_to_hass(self) -> None:
        """Listen for camera updates."""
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

    async def async_camera_image(
        self, width: int | None = None, height: int | None = None
    ) -> bytes | None:
        """Return bytes of camera image.
        Currently not implemented"""
        return None

    def _async_get_webrtc_client_configuration(self) -> WebRTCClientConfiguration:
        """Return the WebRTC client configuration for this camera, including ICE servers."""
        self._last_viewed_at = monotonic()
        if (
            self._cached_config is None
            or self._cached_config_at is None
            or monotonic() - self._cached_config_at >= _WEBRTC_CONFIG_MAX_AGE
        ):
            # The first view after the camera sat idle lands here. Never hand the
            # browser expired TURN credentials, and don't fail the view either:
            # the frontend does not retry. Fetch new credentials for the next view
            # and start this one with Home Assistant's own ICE servers.
            self._async_schedule_webrtc_config_refresh()
            return WebRTCClientConfiguration(
                configuration=RTCConfiguration(ice_servers=[])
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

        _LOGGER.debug("ICE servers for camera %s: %s", self.name, ice_servers)
        configuration = RTCConfiguration(ice_servers=ice_servers)
        # Wyze cameras publish audio/video only. Requesting a data channel
        # makes the HA frontend add an `m=application` section to the offer;
        # the Gwell signaling endpoint silently drops those offers instead of
        # returning an SDP answer.
        return WebRTCClientConfiguration(configuration=configuration)

    async def async_handle_async_webrtc_offer(
        self, offer_sdp: str, session_id: str, send_message: WebRTCSendMessage
    ) -> None:
        """Handle an incoming WebRTC offer from the frontend."""
        started_at = monotonic()
        _LOGGER.debug(
            "Handling WebRTC offer for camera %s with session ID %s",
            self.name,
            session_id,
        )
        _LOGGER.debug(
            "Wyze WebRTC offer started: camera=%s model=%s offer_bytes=%d",
            self.name,
            self.model,
            len(offer_sdp),
        )

        # KVS signed URLs are single-use and short-lived. Limit the setup
        # burst globally and serialize handshakes for this camera.
        async with self._offer_semaphore, self._offer_lock:
            self._replace_active_webrtc_sessions(session_id)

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

            pending = self._pending_candidates.pop(session_id, [])
            for attempt in range(1, WEBRTC_OFFER_ATTEMPTS + 1):
                try:
                    # Always fetch a truly fresh config so the signaling URL
                    # and ICE servers are never stale after a rejected URL.
                    self._last_viewed_at = monotonic()
                    config = await self.config_fetch()
                    signaling_host = (
                        urlparse(str(config.get("signaling_url") or "")).hostname
                        or "unknown"
                    )
                    _LOGGER.debug(
                        "Wyze WebRTC config ready: camera=%s model=%s elapsed=%.2fs host=%s ice_servers=%d attempt=%d",
                        self.name,
                        self.model,
                        monotonic() - started_at,
                        signaling_host,
                        len(config.get("ice_servers", [])),
                        attempt,
                    )

                    session = WyzeCameraWebRTCSession(
                        session_id,
                        self,
                        send_message,
                        config,
                    )
                    self.sessions[session_id] = session
                    await session.send_offer(offer_sdp)
                except InvalidStatus as err:
                    self._discard_webrtc_session(session_id)
                    _LOGGER.warning(
                        "Wyze WebRTC signaling rejected: camera=%s model=%s status=%s attempt=%d/%d",
                        self.name,
                        self.model,
                        getattr(
                            getattr(err, "response", None),
                            "status_code",
                            "unknown",
                        ),
                        attempt,
                        WEBRTC_OFFER_ATTEMPTS,
                    )
                    if attempt == WEBRTC_OFFER_ATTEMPTS:
                        raise
                    await asyncio.sleep(WEBRTC_OFFER_RETRY_DELAY)
                    continue
                except Exception:
                    self._discard_webrtc_session(session_id)
                    raise

                _LOGGER.debug(
                    "Wyze WebRTC SDP offer sent: camera=%s model=%s elapsed=%.2fs attempt=%d",
                    self.name,
                    self.model,
                    monotonic() - started_at,
                    attempt,
                )

                pending.extend(self._pending_candidates.pop(session_id, []))
                if pending:
                    _LOGGER.debug(
                        "Flushing %d buffered ICE candidates for camera %s session %s",
                        len(pending),
                        self.name,
                        session_id,
                    )
                    try:
                        for cand in pending:
                            await session.send_candidate(cand)
                    except Exception:
                        self._discard_webrtc_session(session_id)
                        raise
                return

    def _discard_webrtc_session(self, session_id: str) -> None:
        """Remove a failed session without discarding candidates for a retry."""
        session = self.sessions.pop(session_id, None)
        if session is not None:
            session.close_connection()

    def _replace_active_webrtc_sessions(self, new_session_id: str) -> None:
        """Close older viewers before starting a new Wyze camera session.

        Wyze routes signaling using one account phone ID and some camera
        channels do not reliably answer concurrent viewers. Keeping stale
        sessions alive also makes switching from desktop to mobile fail even
        though the first viewer negotiated successfully.
        """
        for session_id, session in list(self.sessions.items()):
            if session_id == new_session_id:
                continue
            _LOGGER.debug(
                "Replacing existing Wyze WebRTC session: camera=%s old_session=%s",
                self.name,
                session_id,
            )
            session.close_connection()
            self.sessions.pop(session_id, None)
            self._pending_candidates.pop(session_id, None)

    async def async_on_webrtc_candidate(
        self, session_id: str, candidate: RTCIceCandidateInit
    ) -> None:
        """Handle an incoming ICE candidate for a WebRTC session."""
        session = self.sessions.get(session_id)
        if session is None or not session.is_connected:
            self._pending_candidates.setdefault(session_id, []).append(candidate)
            _LOGGER.debug(
                "Buffered ICE candidate for camera %s session %s (session not ready yet)",
                self.name,
                session_id,
            )
            return

        await session.send_candidate(candidate)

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
        self._offer_sent_at: float | None = None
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

    @property
    def is_connected(self) -> bool:
        """Return whether the signaling WebSocket is ready for candidates."""
        return self._connected.is_set() and self.websocket is not None

    async def connect(self):
        """Establish the WebSocket connection to the KVS signaling URL.
        This is called lazily from send_offer() to ensure we have the latest config
        and don't connect too early before the offer is ready."""
        # The signaling_url from get_stream_info() is often *double*-percent-encoded
        # (e.g. "%253A" instead of "%3A"). We must NOT fully URL-decode it because
        # that can change SigV4 canonical encoding and make KVS reject the handshake.
        # Instead, only "undouble" percent-escapes by converting "%25xx" -> "%xx",
        # leaving "%3A", "%2F", etc. intact.
        started_at = monotonic()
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
        _LOGGER.debug(
            "Wyze WebRTC websocket connected: camera=%s model=%s elapsed=%.2fs host=%s",
            self.camera.name,
            getattr(self.camera, "model", "unknown"),
            monotonic() - started_at,
            urlparse(signaling_url).hostname or "unknown",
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
            # Wyze's Gwell WebRTC endpoint routes the offer to the app
            # installation that requested the stream. This must be the same
            # phone_id used by wyzeapy for the API session; a fixed UUID works
            # intermittently on KVS cameras but leaves Gwell cameras waiting
            # forever for an SDP answer.
            "recipientClientId": PHONE_ID,
            "messagePayload": base64.b64encode(
                json.dumps(offer, separators=(",", ":")).encode()
            ).decode(),
        }
        str_payload = json.dumps(payload)
        _LOGGER.debug(
            "Sending SDP offer for camera %s with session ID %s, %s",
            self.camera.name,
            self.session_id,
            str_payload,
        )
        await self.websocket.send(str_payload)
        self._offer_sent_at = monotonic()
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
            "recipientClientId": PHONE_ID,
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
                        _LOGGER.debug(
                            "Wyze WebRTC ICE candidate received: camera=%s model=%s type=%s",
                            self.camera.name,
                            getattr(self.camera, "model", "unknown"),
                            _ice_candidate_type(candidate_data.get("candidate")),
                        )
                        self.callback(WebRTCCandidate(candidate=rtccandidate))
                    case "SDP_ANSWER":
                        # Re-sent offers can produce more than one answer once the
                        # camera joins; forwarding a second answer would corrupt the
                        # frontend's peer connection state, so only the first counts.
                        if self._answered or self.sdp_answer is not None:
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
                        offer_elapsed = (
                            monotonic() - self._offer_sent_at
                            if self._offer_sent_at is not None
                            else -1.0
                        )
                        _LOGGER.debug(
                            "Wyze WebRTC SDP answer received: camera=%s model=%s elapsed=%.2fs %s",
                            self.camera.name,
                            getattr(self.camera, "model", "unknown"),
                            offer_elapsed,
                            _sdp_summary(self.sdp_answer),
                        )
                        self.callback(WebRTCAnswer(answer=self.sdp_answer))
                    case "STATUS_RESPONSE" | "GO_AWAY" | "RECONNECT_ICE_SERVER":
                        raw_status = data.get("statusResponse")
                        status = raw_status if isinstance(raw_status, dict) else {}
                        _LOGGER.debug(
                            "Wyze WebRTC control message: camera=%s model=%s type=%s status_code=%s error_type=%s description=%s",
                            self.camera.name,
                            getattr(self.camera, "model", "unknown"),
                            data.get("messageType"),
                            status.get("statusCode"),
                            status.get("errorType"),
                            status.get("description"),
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
            "run_loop exited for camera %s model %s session %s close_code=%s close_reason=%s",
            self.camera.name,
            getattr(self.camera, "model", "unknown"),
            self.session_id,
            getattr(self.websocket, "close_code", None),
            getattr(self.websocket, "close_reason", None),
        )
