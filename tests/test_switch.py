"""Tests for camera control updates on the Wyze switch platform."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from homeassistant.core import HomeAssistant, callback
from wyzeapy.services.camera_service import Camera
from wyzeapy.types import Event

from custom_components.wyzeapi import switch
from custom_components.wyzeapi.const import CONF_CLIENT, DOMAIN, WYZE_CAMERA_EVENT


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "model,enable_power",
    [("GW_BE1", False), ("WYZE_CAKP2JFUS", False), ("WYZE_CAKP2JFUS", True)],
)
async def test_camera_updates_are_independent_of_power_entity(
    model, enable_power, tmp_path, monkeypatch
) -> None:
    """The shared poll updates controls and events, and is removed on unload."""
    camera = Camera(
        {
            "mac": "AA:BB:CC:DD:EE:FF",
            "nickname": "Front Door",
            "product_type": "Camera",
            "product_model": model,
        }
    )
    service = SimpleNamespace(
        get_cameras=AsyncMock(return_value=[camera]),
        register_updater=Mock(),
        unregister_updater=Mock(),
        start_update_manager=AsyncMock(),
    )

    def as_future(value):
        future = asyncio.get_running_loop().create_future()
        future.set_result(value)
        return future

    client = SimpleNamespace(
        camera_service=as_future(service),
        switch_service=as_future(
            SimpleNamespace(get_switches=AsyncMock(return_value=[]))
        ),
        wall_switch_service=as_future(
            SimpleNamespace(get_switches=AsyncMock(return_value=[]))
        ),
        bulb_service=as_future(SimpleNamespace(get_bulbs=AsyncMock(return_value=[]))),
    )
    entry = SimpleNamespace(entry_id="entry-id", async_on_unload=Mock())
    hass = HomeAssistant(str(tmp_path))
    hass.data[DOMAIN] = {entry.entry_id: {CONF_CLIENT: client}}
    monkeypatch.setattr(switch.dr, "async_get", Mock())
    add_entities = Mock()

    await switch.async_setup_entry(hass, entry, add_entities)

    entities, _ = add_entities.call_args.args
    power = next(
        (entity for entity in entities if isinstance(entity, switch.WyzeSwitch)), None
    )
    assert (power is None) == (model == "GW_BE1")
    power_write = Mock()
    if enable_power:
        assert power is not None
        power.hass = hass
        power.async_schedule_update_ha_state = power_write
        await power.async_added_to_hass()

    notifications = next(
        entity
        for entity in entities
        if isinstance(entity, switch.WyzeCameraNotificationSwitch)
    )
    notifications.hass = hass
    notifications.async_write_ha_state = Mock()
    await notifications.async_added_to_hass()

    events = []

    @callback
    def collect_event(event):
        events.append(event)

    hass.bus.async_listen(WYZE_CAMERA_EVENT, collect_event)
    service.register_updater.assert_called_once_with(camera, 30)
    service.start_update_manager.assert_awaited_once()
    assert not notifications.available
    publish_update = camera.callback_function
    assert callable(publish_update)

    camera.available = True
    camera.notify = True
    publish_update(camera)
    await hass.async_block_till_done()
    assert notifications.available and notifications.is_on
    notifications.async_write_ha_state.assert_called_once()
    if enable_power:
        power_write.assert_called_once()

    camera.last_event_ts += 1
    camera.last_event = Event({"file_list": [], "tag_list": ["motion"]})
    publish_update(camera)
    publish_update(camera)
    await hass.async_block_till_done()
    assert len(events) == 1
    assert events[0].data["tag_list"] == ["motion"]

    camera.available = False
    publish_update(camera)
    await hass.async_block_till_done()
    assert not notifications.available

    entry.async_on_unload.call_args.args[0]()
    service.unregister_updater.assert_called_once_with(camera)
    notifications.async_write_ha_state.reset_mock()
    publish_update(camera)
    await hass.async_block_till_done()
    notifications.async_write_ha_state.assert_not_called()
