"""Tests for removing H.264 packetization mode 0 from the WebRTC offer."""

from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, Mock

import pytest

from custom_components.wyzeapi.camera import WyzeCameraWebRTCSession, strip_h264_mode0

AUDIO = [
    "m=audio 9 UDP/TLS/RTP/SAVPF 111 104",
    "a=rtpmap:111 opus/48000/2",
    "a=fmtp:111 minptime=10;useinbandfec=1",
    "a=rtpmap:104 ISAC/32000",
]
VIDEO_HEAD = "m=video 9 UDP/TLS/RTP/SAVPF 96 97 102 103 104 105"
VP8 = [
    "a=rtpmap:96 VP8/90000",
    "a=rtcp-fb:96 nack",
    "a=rtpmap:97 rtx/90000",
    "a=fmtp:97 apt=96",
]
MODE1 = [
    "a=rtpmap:102 H264/90000",
    "a=rtcp-fb:102 nack pli",
    "a=fmtp:102 level-asymmetry-allowed=1;packetization-mode=1;profile-level-id=42e01f",
    "a=rtpmap:103 rtx/90000",
    "a=fmtp:103 apt=102",
]
MODE0 = [
    "a=rtpmap:104 H264/90000",
    "a=rtcp-fb:104 nack pli",
    "a=fmtp:104 level-asymmetry-allowed=1;packetization-mode=0;profile-level-id=42e01f",
    "a=rtpmap:105 rtx/90000",
    "a=fmtp:105 apt=104",
]


def _sdp(*lines):
    return "\r\n".join(["v=0", *lines]) + "\r\n"


def test_mode0_and_its_rtx_are_removed():
    offer = _sdp(*AUDIO, VIDEO_HEAD, *VP8, *MODE1, *MODE0)

    assert strip_h264_mode0(offer) == _sdp(
        *AUDIO, "m=video 9 UDP/TLS/RTP/SAVPF 96 97 102 103", *VP8, *MODE1
    )


def test_audio_payload_with_same_number_is_kept():
    """Payload numbers are per section; audio 104 is not video 104."""
    stripped = strip_h264_mode0(_sdp(*AUDIO, VIDEO_HEAD, *VP8, *MODE1, *MODE0))

    assert "a=rtpmap:104 ISAC/32000\r\n" in stripped
    assert "m=audio 9 UDP/TLS/RTP/SAVPF 111 104\r\n" in stripped


def test_unix_line_endings_are_kept():
    offer = _sdp(VIDEO_HEAD, *VP8, *MODE1, *MODE0).replace("\r\n", "\n")

    stripped = strip_h264_mode0(offer)

    assert "\r" not in stripped
    assert "m=video 9 UDP/TLS/RTP/SAVPF 96 97 102 103\n" in stripped


@pytest.mark.parametrize(
    "lines",
    [
        [VIDEO_HEAD, *VP8, *MODE1],  # nothing to strip
        ["m=video 9 UDP/TLS/RTP/SAVPF 96 97 104 105", *VP8, *MODE0],  # mode 0 only
    ],
)
def test_offer_unchanged_without_a_mode1_alternative(lines):
    offer = _sdp(*AUDIO, *lines)

    assert strip_h264_mode0(offer) is offer


@pytest.mark.asyncio
async def test_camera_receives_stripped_offer():
    session = WyzeCameraWebRTCSession(
        "1",
        cast(Any, SimpleNamespace(name="Test camera")),
        Mock(),
        {"signaling_url": "wss://example.invalid"},
    )
    session.websocket = cast(Any, SimpleNamespace(send=AsyncMock()))
    offer = _sdp(*AUDIO, VIDEO_HEAD, *VP8, *MODE1, *MODE0)

    await session.send_offer(offer)

    assert session.sdp_offer == strip_h264_mode0(offer)
    assert "packetization-mode=0" not in session.sdp_offer
