"""Tests for the sensors paired with a Wyze Sense Hub."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

from aiohttp import ClientConnectionError
from homeassistant.components.binary_sensor import BinarySensorDeviceClass
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.update_coordinator import UpdateFailed
import pytest
from wyzeapy.exceptions import AccessTokenError, RateLimitError, RefreshTokenError
from wyzeapy.services.sensor_service import Sensor
from wyzeapy.types import Device

from custom_components.wyzeapi import binary_sensor
from custom_components.wyzeapi.const import DOMAIN, HUB_SENSORS
from custom_components.wyzeapi.hub_sensors import WyzeHubSensorCoordinator
from custom_components.wyzeapi.sensor import (
    WyzeHubSensorBattery,
    WyzeHumiditySensor,
    WyzeTemperatureSensor,
)


def _raw(product_type: str, mac: str = "AA", conn_state: int = 1, **params) -> dict:
    return {
        "product_type": product_type,
        "product_model": "MODEL",
        "mac": mac,
        "nickname": "Name",
        "conn_state": conn_state,
        "device_params": params,
    }


def _coordinator(*raw: dict) -> WyzeHubSensorCoordinator:
    """Return a coordinator holding these devices, without Home Assistant."""
    coordinator = WyzeHubSensorCoordinator.__new__(WyzeHubSensorCoordinator)
    coordinator.data = {item["mac"]: Sensor(item) for item in raw}
    coordinator.last_update_success = True
    coordinator._sensor_service = SimpleNamespace(get_object_list=AsyncMock())
    return coordinator


@pytest.mark.parametrize(
    ("product_type", "key", "device_class"),
    [
        ("ContactSensor", "open_close_state", BinarySensorDeviceClass.DOOR),
        ("MotionSensor", "motion_state", BinarySensorDeviceClass.MOTION),
        ("LeakSensor", "ws_detect_state", BinarySensorDeviceClass.MOISTURE),
    ],
)
def test_binary_sensor_state(product_type, key, device_class) -> None:
    def entity(**params):
        coordinator = _coordinator(_raw(product_type, **params))
        return binary_sensor.WyzeSensor(coordinator, coordinator.data["AA"])

    assert entity(**{key: 1}).is_on is True
    assert entity(**{key: 0}).is_on is False
    # Not reported is unknown, not closed or dry.
    assert entity().is_on is None
    assert entity().device_class is device_class


def test_leak_values_above_one_are_wet() -> None:
    coordinator = _coordinator(_raw("LeakSensor", ws_detect_state=2))
    assert binary_sensor.WyzeSensor(coordinator, coordinator.data["AA"]).is_on is True


def test_temperature_and_humidity() -> None:
    coordinator = _coordinator(
        _raw("TemperatureHumidity", th_sensor_temperature="64.5", th_sensor_humidity=41)
    )
    sensor = coordinator.data["AA"]
    assert WyzeTemperatureSensor(coordinator, sensor).native_value == 64.5
    assert WyzeHumiditySensor(coordinator, sensor).native_value == 41


@pytest.mark.parametrize(
    ("params", "expected"),
    [({"voltage": 39}, 39), ({"voltage": 107}, 100), ({"voltage": 0}, 0), ({}, None)],
)
def test_battery(params, expected) -> None:
    coordinator = _coordinator(_raw("ContactSensor", **params))
    entity = WyzeHubSensorBattery(coordinator, coordinator.data["AA"])
    assert entity.native_value == expected
    assert entity.unique_id == "AA-battery"


def test_availability() -> None:
    coordinator = _coordinator(_raw("ContactSensor", open_close_state=0))
    entity = binary_sensor.WyzeSensor(coordinator, coordinator.data["AA"])
    assert entity.available
    coordinator.data = {"AA": Sensor(_raw("ContactSensor", conn_state=0))}
    assert not entity.available
    coordinator.data = {}
    assert not entity.available


@pytest.mark.asyncio
async def test_setup_adds_only_binary_types() -> None:
    coordinator = _coordinator(
        _raw("ContactSensor", "A"),
        _raw("MotionSensor", "B"),
        _raw("LeakSensor", "C"),
        _raw("TemperatureHumidity", "D"),
    )
    hass = SimpleNamespace(data={DOMAIN: {"id": {HUB_SENSORS: coordinator}}})
    add = Mock()
    await binary_sensor.async_setup_entry(hass, SimpleNamespace(entry_id="id"), add)
    assert [e.unique_id for e in add.call_args.args[0]] == [
        "A-motion",
        "B-motion",
        "C-motion",
    ]


@pytest.mark.asyncio
async def test_one_request_updates_every_sensor() -> None:
    coordinator = _coordinator()
    fetch = coordinator._sensor_service.get_object_list
    fetch.return_value = [
        Device(_raw("ContactSensor", "A", open_close_state=1)),
        Device(_raw("LeakSensor", "B")),
        Device(_raw("Camera", "C")),
    ]
    data = await coordinator._async_update_data()
    assert set(data) == {"A", "B"}
    assert data["A"].device_params == {"open_close_state": 1}
    fetch.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (RefreshTokenError("x"), ConfigEntryAuthFailed),
        (AccessTokenError("x"), UpdateFailed),
        (RateLimitError("x"), UpdateFailed),
        (ClientConnectionError(), UpdateFailed),
        (TimeoutError(), UpdateFailed),
        (TypeError(), UpdateFailed),
    ],
)
async def test_update_errors(error, expected) -> None:
    coordinator = _coordinator()
    coordinator._sensor_service.get_object_list.side_effect = error
    with pytest.raises(expected):
        await coordinator._async_update_data()
