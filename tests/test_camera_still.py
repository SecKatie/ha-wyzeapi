"""Tests for the still image Wyze camera entities serve."""

import json
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from custom_components.wyzeapi import camera as camera_module
from custom_components.wyzeapi.camera import WyzeCamera


def _camera(thumb_url="", thumb_ts=0, event=None):
    return SimpleNamespace(
        mac="HL_PAN4_TEST",
        nickname="Cam Pan",
        product_model="HL_PAN4",
        available=True,
        on=True,
        device_params={
            "camera_thumbnails": {
                "thumbnails_url": thumb_url,
                "thumbnails_ts": thumb_ts,
            }
        },
        last_event=event,
    )


def _event(ts, url):
    return SimpleNamespace(
        event_ts=ts,
        file_list=[{"type": 2, "url": "https://clip.invalid/v.mp4"}, {"type": 1, "url": url}],
    )


class _Response:
    def __init__(self, status, body=b"", content_type="image/jpeg"):
        self.status = status
        self._body = body
        self.content_type = content_type

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def read(self):
        return self._body

    async def json(self, content_type=None):
        return json.loads(self._body)


def _link(download):
    """What a Wyze image link answers: its download link, as a JSON string."""
    return _Response(200, json.dumps(download).encode(), "application/json")


def _entity(device, responses, monkeypatch):
    service = Mock()
    service._auth_lib.require_token.return_value.access_token = "token"
    entity = WyzeCamera(service, device)
    entity.hass = Mock()
    session = Mock(get=Mock(side_effect=lambda url, **_kw: responses[url]))
    monkeypatch.setattr(camera_module, "async_get_clientsession", lambda _hass: session)
    return entity, session


def test_newest_image_wins():
    newer_event = _camera("https://thumb.invalid/a.jpg", 100, _event(200, "https://ev.invalid/b.jpg"))
    assert WyzeCamera(Mock(), newer_event)._latest_still_url() == "https://ev.invalid/b.jpg"

    newer_thumb = _camera("https://thumb.invalid/a.jpg", 300, _event(200, "https://ev.invalid/b.jpg"))
    assert WyzeCamera(Mock(), newer_thumb)._latest_still_url() == "https://thumb.invalid/a.jpg"

    assert WyzeCamera(Mock(), _camera())._latest_still_url() is None


@pytest.mark.asyncio
async def test_link_is_resolved_with_the_account_token(monkeypatch):
    url, blob = "https://thumb.invalid/a.jpg", "https://blob.invalid/a.jpg"
    entity, session = _entity(
        _camera(url, 1), {url: _link(blob), blob: _Response(200, b"jpeg")}, monkeypatch
    )

    assert await entity.async_camera_image() == b"jpeg"
    first, second = session.get.call_args_list
    assert first.args == (url,)
    assert first.kwargs["headers"]["wyze-authorization"] == "token"
    # The download link is signed itself and must not get the token.
    assert second.args == (blob,) and "headers" not in second.kwargs


@pytest.mark.asyncio
async def test_link_that_serves_the_image_directly(monkeypatch):
    url = "https://thumb.invalid/a.jpg"
    entity, session = _entity(_camera(url, 1), {url: _Response(200, b"jpeg")}, monkeypatch)

    assert await entity.async_camera_image() == b"jpeg"
    assert session.get.call_count == 1


@pytest.mark.asyncio
async def test_image_is_fetched_once_per_link(monkeypatch):
    url, blob = "https://thumb.invalid/a.jpg", "https://blob.invalid/a.jpg"
    entity, session = _entity(
        _camera(url, 1), {url: _link(blob), blob: _Response(200, b"jpeg")}, monkeypatch
    )

    assert await entity.async_camera_image() == b"jpeg"
    assert await entity.async_camera_image() == b"jpeg"
    assert session.get.call_count == 2


@pytest.mark.asyncio
async def test_failed_link_keeps_last_image(monkeypatch):
    first, second = "https://thumb.invalid/a.jpg", "https://thumb.invalid/b.jpg"
    blob = "https://blob.invalid/a.jpg"
    device = _camera(first, 1)
    entity, _ = _entity(
        device,
        {first: _link(blob), blob: _Response(200, b"old"), second: _Response(401)},
        monkeypatch,
    )

    assert await entity.async_camera_image() == b"old"
    device.device_params["camera_thumbnails"] = {"thumbnails_url": second, "thumbnails_ts": 2}
    assert await entity.async_camera_image() == b"old"


@pytest.mark.asyncio
async def test_link_without_download_keeps_last_image(monkeypatch):
    url = "https://thumb.invalid/a.jpg"
    entity, _ = _entity(
        _camera(url, 1),
        {url: _Response(200, b'{"error": "nope"}', "application/json")},
        monkeypatch,
    )
    assert await entity.async_camera_image() is None


@pytest.mark.asyncio
async def test_no_image_yet_returns_none(monkeypatch):
    entity, session = _entity(_camera(), {}, monkeypatch)
    assert await entity.async_camera_image() is None
    session.get.assert_not_called()
