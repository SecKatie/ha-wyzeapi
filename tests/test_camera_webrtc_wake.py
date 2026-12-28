"""Tests for waking battery cameras and resending the WebRTC offer."""

import asyncio
import base64
import json
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, Mock

import pytest
from homeassistant.components.camera import WebRTCAnswer
from webrtc_models import RTCIceCandidateInit

from custom_components.wyzeapi import camera as camera_module
from custom_components.wyzeapi.camera import WyzeCamera, WyzeCameraWebRTCSession


def _entity(product_model):
    service = SimpleNamespace(
        get_stream_info=AsyncMock(
            return_value={"signaling_url": "wss://example.invalid", "ice_servers": []}
        ),
        turn_on=AsyncMock(),
    )
    device = SimpleNamespace(
        nickname="Test camera",
        mac="test-camera",
        product_model=product_model,
        available=True,
        on=True,
    )
    return WyzeCamera(service, device), service


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("product_model", "woken"),
    [
        ("AN_RSCW", True),  # Battery Cam Pro
        ("GW_GC1", False),  # wired, same device management API
        ("LD_CFP", False),  # wired, same device management API
        ("WVOD1", False),  # battery, older API, wake not needed
        ("WYZE_CAKP2JFUS", False),
    ],
)
async def test_offer_wakes_only_battery_cameras(monkeypatch, product_model, woken):
    """Waking a wired camera would power on one the user turned off."""
    entity, service = _entity(product_model)
    session = Mock(send_offer=AsyncMock())
    monkeypatch.setattr(
        camera_module, "WyzeCameraWebRTCSession", Mock(return_value=session)
    )

    await entity.async_handle_async_webrtc_offer("test-offer", "1", Mock())

    assert service.turn_on.await_count == (1 if woken else 0)
    session.send_offer.assert_awaited_once_with("test-offer")


def _session():
    session = WyzeCameraWebRTCSession(
        "1",
        cast(Any, SimpleNamespace(name="Test camera")),
        Mock(),
        {"signaling_url": "wss://example.invalid"},
    )
    session.websocket = cast(Any, SimpleNamespace(send=AsyncMock()))
    session._connected.set()
    return session


@pytest.fixture
def instant_sleep(monkeypatch):
    """Make the 4 second resend delay yield without waiting."""
    real_sleep = asyncio.sleep
    monkeypatch.setattr(camera_module.asyncio, "sleep", lambda _: real_sleep(0))


async def _wait_for_sends(session, count):
    for _ in range(100):
        if session.websocket.send.await_count >= count:
            return
        await asyncio.sleep(0)
    raise AssertionError(f"only {session.websocket.send.await_count} sends")


@pytest.mark.asyncio
@pytest.mark.usefixtures("instant_sleep")
async def test_offer_and_candidates_resent_until_answered():
    session = _session()
    await session.send_offer("test-offer")
    await session.send_candidate(
        RTCIceCandidateInit(candidate="candidate:1 1 udp 1 192.0.2.1 9 typ host")
    )
    offer, candidate = [c.args[0] for c in session.websocket.send.await_args_list]

    await _wait_for_sends(session, 6)
    session._answered = True
    assert session._reoffer_task is not None
    await session._reoffer_task

    sent = [c.args[0] for c in session.websocket.send.await_args_list]
    assert sent[2:6] == [offer, candidate, offer, candidate]
    assert json.loads(offer)["action"] == "SDP_OFFER"


@pytest.mark.asyncio
@pytest.mark.usefixtures("instant_sleep")
async def test_resend_gives_up_after_ten_attempts(caplog):
    session = _session()
    await session.send_offer("test-offer")
    assert session._reoffer_task is not None
    await session._reoffer_task

    assert session.websocket.send.await_count == 11
    assert "never answered the WebRTC offer" in caplog.text


@pytest.mark.asyncio
async def test_close_cancels_resend():
    session = _session()
    await session.send_offer("test-offer")
    task = session._reoffer_task
    assert task is not None

    session.close_connection()
    with pytest.raises(asyncio.CancelledError):
        await task


def _answer_message(sdp):
    payload = base64.b64encode(json.dumps({"type": "answer", "sdp": sdp}).encode())
    return json.dumps({"messageType": "SDP_ANSWER", "messagePayload": payload.decode()})


class _Messages:
    """Async-iterable websocket that yields fixed messages."""

    def __init__(self, messages):
        self._messages = iter(messages)

    def __aiter__(self):
        return self

    async def __anext__(self):
        try:
            return next(self._messages)
        except StopIteration:
            raise StopAsyncIteration from None


@pytest.mark.asyncio
async def test_only_first_answer_is_forwarded():
    """A resent offer can be answered twice; the second answer is dropped."""
    session = _session()
    session.websocket = cast(
        Any, _Messages([_answer_message("v=0 first"), _answer_message("v=0 second")])
    )

    await session.run_loop()

    callback = cast(Mock, session.callback)
    assert callback.call_count == 1
    answer = callback.call_args.args[0]
    assert isinstance(answer, WebRTCAnswer)
    assert answer.answer == "v=0 first"
