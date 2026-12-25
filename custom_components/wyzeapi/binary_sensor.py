"""
This module describes the connection between Home Assistant and Wyze for the Sensors
"""

import logging
import time
from typing import Callable, List, Any

from homeassistant.components.binary_sensor import (
    BinarySensorEntity,
    BinarySensorDeviceClass,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import ATTR_ATTRIBUTION
from homeassistant.core import HomeAssistant
from wyzeapy import CameraService
from wyzeapy.services.camera_service import Camera
from wyzeapy.services.sensor_service import Sensor
from wyzeapy.types import DeviceTypes
from .token_manager import token_exception_handler

from .const import DOMAIN, HUB_SENSORS
from .hub_sensors import WyzeHubSensorCoordinator, WyzeHubSensorEntity

_LOGGER = logging.getLogger(__name__)
ATTRIBUTION = "Data provided by Wyze"

# The device parameter that holds the state, and the device class, per type
_STATES = {
    DeviceTypes.CONTACT_SENSOR: ("open_close_state", BinarySensorDeviceClass.DOOR),
    DeviceTypes.MOTION_SENSOR: ("motion_state", BinarySensorDeviceClass.MOTION),
    DeviceTypes.LEAK_SENSOR: ("ws_detect_state", BinarySensorDeviceClass.MOISTURE),
}


@token_exception_handler
async def async_setup_entry(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    async_add_entities: Callable[[List[Any], bool], None],
):
    """
    This function sets up the config entry for use in Home Assistant

    :param hass: Home Assistant instance
    :param config_entry: The current config_entry
    :param async_add_entities: This function adds entities to the config_entry
    :return:
    """

    _LOGGER.debug("""Creating new WyzeApi binary sensor component""")
    coordinator: WyzeHubSensorCoordinator = hass.data[DOMAIN][config_entry.entry_id][
        HUB_SENSORS
    ]

    async_add_entities(
        [
            WyzeSensor(coordinator, sensor)
            for sensor in coordinator.data.values()
            if sensor.type in _STATES
        ],
        False,
    )


class WyzeSensor(WyzeHubSensorEntity, BinarySensorEntity):
    """A contact, motion or leak sensor paired with a Wyze Sense Hub."""

    _attr_has_entity_name = True
    _attr_name = None

    def __init__(self, coordinator: WyzeHubSensorCoordinator, sensor: Sensor) -> None:
        """Initialize the binary sensor."""
        super().__init__(coordinator, sensor)
        self._state_key, self._attr_device_class = _STATES[sensor.type]
        # Every type uses this suffix, to match IDs from earlier versions.
        self._attr_unique_id = f"{sensor.mac}-motion"

    @property
    def is_on(self) -> bool | None:
        """Return the state, or None if Wyze doesn't report one."""
        value = self._param(self._state_key)
        # Leak sensors also report values above 1 when wet.
        return None if value is None else value >= 1


class WyzeCameraMotion(BinarySensorEntity):
    """
    A representation of the Wyze Camera for use as a binary sensor in Home Assistant
    """

    _is_on = False
    _last_event = time.time() * 1000

    def __init__(self, camera_service: CameraService, camera: Camera):
        self._camera_service = camera_service
        self._camera = camera

    @property
    def device_info(self):
        return {
            "identifiers": {(DOMAIN, self._camera.mac)},
            "name": self.name,
            "manufacturer": "WyzeLabs",
            "model": self._camera.product_model,
        }

    @property
    def available(self) -> bool:
        return self._camera.available

    @property
    def name(self):
        """Return the display name of this switch."""
        return self._camera.nickname

    @property
    def should_poll(self) -> bool:
        return False

    @property
    def is_on(self):
        """Return true if the binary sensor is on"""
        return self._is_on

    @property
    def unique_id(self):
        return "{}-motion".format(self._camera.mac)

    @property
    def extra_state_attributes(self):
        """Return device attributes of the entity."""
        return {
            ATTR_ATTRIBUTION: ATTRIBUTION,
            "device model": self._camera.product_model,
            "mac": self.unique_id,
        }

    @property
    def device_class(self):
        return BinarySensorDeviceClass.MOTION

    async def async_added_to_hass(self) -> None:
        await self._camera_service.register_for_updates(
            self._camera, self.process_update
        )

    async def async_will_remove_from_hass(self) -> None:
        await self._camera_service.deregister_for_updates(self._camera)

    @token_exception_handler
    def process_update(self, camera: Camera) -> None:
        """
        Is called by the update worker for events to update the values in this sensor

        :param camera: An updated version of the current camera
        """
        self._camera = camera

        if camera.last_event_ts > self._last_event:
            self._is_on = True
            self._last_event = camera.last_event_ts
        else:
            self._is_on = False
            self._last_event = camera.last_event_ts

        self.schedule_update_ha_state()
