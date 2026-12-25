"""Polling for the sensors paired with a Wyze Sense Hub."""

from __future__ import annotations

from datetime import timedelta
import logging

from aiohttp import ClientError
from wyzeapy.exceptions import (
    AccessTokenError,
    LoginError,
    RateLimitError,
    RefreshTokenError,
    UnknownApiError,
)
from wyzeapy.services.sensor_service import Sensor, SensorService
from wyzeapy.types import DeviceTypes

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.update_coordinator import (
    CoordinatorEntity,
    DataUpdateCoordinator,
    UpdateFailed,
)

from .const import DOMAIN

_LOGGER = logging.getLogger(__name__)

# One request returns every sensor, so this is the request rate for the whole
# account, however many sensors it has. wyzeapy's own sensor updates share a
# device list that is refreshed only every five minutes, which is too slow for
# doors and leaks. homebridge-wyze-smart-home polls the same list at this rate.
HUB_SENSOR_INTERVAL = timedelta(seconds=30)

HUB_SENSOR_TYPES = (
    DeviceTypes.CONTACT_SENSOR,
    DeviceTypes.MOTION_SENSOR,
    DeviceTypes.LEAK_SENSOR,
    DeviceTypes.TEMPERATURE_HUMIDITY,
)


class WyzeHubSensorCoordinator(DataUpdateCoordinator[dict[str, Sensor]]):
    """Read all hub sensors with a single request, keyed by MAC address."""

    config_entry: ConfigEntry

    def __init__(
        self,
        hass: HomeAssistant,
        config_entry: ConfigEntry,
        sensor_service: SensorService,
        sensors: list[Sensor],
    ) -> None:
        """Start from the sensors already fetched during setup."""
        super().__init__(
            hass,
            _LOGGER,
            config_entry=config_entry,
            name="Wyze hub sensors",
            update_interval=HUB_SENSOR_INTERVAL,
        )
        self._sensor_service = sensor_service
        self.data = {sensor.mac: sensor for sensor in sensors}

    async def _async_update_data(self) -> dict[str, Sensor]:
        """Fetch the device list and keep the hub sensors."""
        try:
            devices = await self._sensor_service.get_object_list()
        except (RefreshTokenError, LoginError) as err:
            raise ConfigEntryAuthFailed("Wyze rejected the saved login") from err
        except AccessTokenError as err:
            # wyzeapy refreshes the expired token on the next request.
            raise UpdateFailed("The Wyze access token expired") from err
        except RateLimitError as err:
            raise UpdateFailed("Wyze is rate limiting requests") from err
        except (
            ClientError,
            TimeoutError,
            UnknownApiError,
            KeyError,
            TypeError,
            ValueError,
        ) as err:
            raise UpdateFailed(f"Could not read the Wyze sensors: {err!r}") from err

        return {
            device.mac: Sensor(device.raw_dict)
            for device in devices
            if device.type in HUB_SENSOR_TYPES
        }


class WyzeHubSensorEntity(CoordinatorEntity[WyzeHubSensorCoordinator]):
    """Base for entities that show a value of one hub sensor."""

    _attr_attribution = "Data provided by Wyze"

    def __init__(self, coordinator: WyzeHubSensorCoordinator, sensor: Sensor) -> None:
        """Initialize the entity."""
        super().__init__(coordinator)
        self._mac = sensor.mac
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, sensor.mac)},
            name=sensor.nickname,
            manufacturer="WyzeLabs",
            model=sensor.product_model,
        )

    @property
    def available(self) -> bool:
        """Return False if Wyze can't be read or reports the sensor offline."""
        sensor = self.coordinator.data.get(self._mac)
        return (
            super().available
            and sensor is not None
            and getattr(sensor, "conn_state", 1) != 0
        )

    def _param(self, key: str) -> float | None:
        """Return a numeric device parameter, or None if it isn't reported."""
        sensor = self.coordinator.data.get(self._mac)
        if sensor is None:
            return None
        try:
            return float((sensor.device_params or {})[key])
        except (KeyError, TypeError, ValueError):
            return None
