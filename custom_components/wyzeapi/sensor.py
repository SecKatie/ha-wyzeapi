"""Platform for sensor integration."""

from collections.abc import Callable
import datetime
import json
import logging
from typing import Any, cast

from wyzeapy import Wyzeapy
from wyzeapy.services.air_purifier_service import AirPurifier
from wyzeapy.services.camera_service import Camera
from wyzeapy.services.irrigation_service import Irrigation, IrrigationService
from wyzeapy.services.lock_service import Lock
from wyzeapy.services.switch_service import Switch, SwitchUsageService
from wyzeapy.services.vacuum_service import Vacuum, VacuumService

from homeassistant.components.sensor import (
    RestoreSensor,
    SensorDeviceClass,
    SensorEntity,
    SensorStateClass,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import (
    ATTR_ATTRIBUTION,
    PERCENTAGE,
    EntityCategory,
    UnitOfEnergy,
    UnitOfTime,
)
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity import DeviceInfo
import homeassistant.helpers.entity_registry as er
from homeassistant.helpers.event import (
    async_track_state_change_event,
    async_track_time_change,
)

from .const import (
    AIR_PURIFIER_UPDATED,
    CAMERA_UPDATED,
    CONF_CLIENT,
    DOMAIN,
    LOCK_UPDATED,
    RESET_BUTTON_PRESSED,
)
from .token_manager import token_exception_handler

_LOGGER = logging.getLogger(__name__)
ATTRIBUTION = "Data provided by Wyze"
CAMERAS_WITH_BATTERIES = ["WVOD1", "HL_WCO2", "AN_RSCW", "GW_BE1", "GW_DBD"]
OUTDOOR_PLUGS = ["WLPPO"]


@token_exception_handler
async def async_setup_entry(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    async_add_entities: Callable[[list[Any], bool], None],
) -> None:
    """This function sets up the config_entry.

    :param hass: Home Assistant instance
    :param config_entry: The current config_entry
    :param async_add_entities: This function adds entities to the config_entry
    :return:
    """
    _LOGGER.debug("""Creating new WyzeApi sensor component""")
    client: Wyzeapy = hass.data[DOMAIN][config_entry.entry_id][CONF_CLIENT]

    # Get the list of locks so that we can create lock and keypad battery sensors
    lock_service = await client.lock_service
    camera_service = await client.camera_service
    switch_usage_service = await client.switch_usage_service
    irrigation_service = await client.irrigation_service
    air_purifier_service = await client.air_purifier_service
    vacuum_service = await client.vacuum_service

    locks = await lock_service.get_locks()
    sensors = []
    for lock in locks:
        sensors.append(WyzeLockBatterySensor(lock, WyzeLockBatterySensor.LOCK_BATTERY))
        sensors.append(
            WyzeLockBatterySensor(lock, WyzeLockBatterySensor.KEYPAD_BATTERY)
        )

    cameras = await camera_service.get_cameras()
    sensors.extend(
        [
            WyzeCameraBatterySensor(camera)
            for camera in cameras
            if camera.product_model in CAMERAS_WITH_BATTERIES
        ]
    )

    plugs = await switch_usage_service.get_switches()
    for plug in plugs:
        if plug.product_model in OUTDOOR_PLUGS:
            sensors.append(WyzePlugEnergySensor(plug, switch_usage_service))
            sensors.append(WyzePlugDailyEnergySensor(plug))

    air_purifiers = await air_purifier_service.get_air_purifiers()
    for air_purifier in air_purifiers:
        sensors.append(WyzeAirPurifierAQISensor(air_purifier))
        sensors.append(WyzeAirPurifierHourlyMaxAQISensor(air_purifier))

    # Get all irrigation devices
    irrigation_devices = await irrigation_service.get_irrigations()

    # Create sensor entities for each irrigation device
    for device in irrigation_devices:
        # Update the device to get its properties
        device = await irrigation_service.update(device)
        sensors.extend(
            [
                WyzeIrrigationRSSI(irrigation_service, device),
                WyzeIrrigationIP(irrigation_service, device),
                WyzeIrrigationSSID(irrigation_service, device),
            ]
        )

    for vacuum in await vacuum_service.get_vacuums():
        sensors.extend(
            [
                WyzeVacuumLastCleanSizeSensor(vacuum_service, vacuum),
                WyzeVacuumLastCleanDurationSensor(vacuum_service, vacuum),
                WyzeVacuumLastCleanFinishedSensor(vacuum_service, vacuum),
            ]
        )

    async_add_entities(sensors, True)


class WyzeLockBatterySensor(SensorEntity):
    """Representation of a Wyze Lock or Lock Keypad Battery."""

    @property
    def enabled(self):
        """Return if the sensor is enabled."""
        return self._enabled

    LOCK_BATTERY = "lock_battery"
    KEYPAD_BATTERY = "keypad_battery"

    _attr_device_class = SensorDeviceClass.BATTERY
    _attr_native_unit_of_measurement = PERCENTAGE
    _attr_should_poll = False

    def __init__(self, lock, battery_type) -> None:
        """Initialize the sensor."""
        self._enabled = None
        self._lock = lock
        self._battery_type = battery_type
        # make the battery unavailable by default, this will be toggled after the first update from the battery entity that
        # has battery data.
        self._available = False

    @callback
    def handle_lock_update(self, lock: Lock) -> None:
        """Helper function to Enable lock when Keypad has a battery.

        Make it avaliable when either the lock battery or keypad battery exists.
        """
        self._lock = lock
        if self._lock.raw_dict.get("power") and self._battery_type == self.LOCK_BATTERY:
            self._available = True
        if (
            self._lock.raw_dict.get("keypad", {}).get("power")
            and self._battery_type == self.KEYPAD_BATTERY
        ):
            if self.enabled is False:
                self.enabled = True
            self._available = True
        self.async_write_ha_state()

    async def async_added_to_hass(self) -> None:
        """Add listener on startup."""
        self.async_on_remove(
            async_dispatcher_connect(
                self.hass,
                f"{LOCK_UPDATED}-{self._lock.mac}",
                self.handle_lock_update,
            )
        )

    @property
    def name(self) -> str:
        """Name of the Sensor."""
        battery_type = self._battery_type.replace("_", " ").title()
        return f"{self._lock.nickname} {battery_type}"

    @property
    def unique_id(self):
        """Unique ID of the sensor."""
        return f"{self._lock.nickname}.{self._battery_type}"

    @property
    def available(self) -> bool:
        """Return if the sensor is available."""
        return self._available

    @property
    def entity_registry_enabled_default(self) -> bool:
        """Return if the entity should be enabled."""
        if self._battery_type == self.KEYPAD_BATTERY:
            # The keypad battery may not be available if the lock has no keypad
            return False
        # The battery voltage will always be available for the lock
        return True

    @property
    def device_info(self):
        """Return the device info."""
        return {
            "identifiers": {(DOMAIN, self._lock.mac)},
            "connections": {
                (
                    dr.CONNECTION_NETWORK_MAC,
                    self._lock.mac,
                )
            },
            "name": self._lock.nickname,
        }

    @property
    def extra_state_attributes(self):
        """Return device attributes of the entity."""
        return {
            ATTR_ATTRIBUTION: ATTRIBUTION,
            "device model": f"{self._lock.product_model}.{self._battery_type}",
        }

    @property
    def native_value(self):
        """Return the state of the device."""
        if self._battery_type == self.LOCK_BATTERY:
            return str(self._lock.raw_dict.get("power"))
        if self._battery_type == self.KEYPAD_BATTERY:
            return str(self._lock.raw_dict.get("keypad", {}).get("power"))
        return 0

    @enabled.setter
    def enabled(self, value):
        self._enabled = value


class WyzeCameraBatterySensor(SensorEntity):
    """Representation of a Wyze Camera Battery."""

    _attr_device_class = SensorDeviceClass.BATTERY
    _attr_native_unit_of_measurement = PERCENTAGE
    _attr_should_poll = False

    def __init__(self, camera) -> None:
        """Initialize the sensor."""
        self._camera = camera

    @callback
    def handle_camera_update(self, camera: Camera) -> None:
        """Handle camera updates."""
        self._camera = camera
        self.async_write_ha_state()

    async def async_added_to_hass(self) -> None:
        """Add listener on startup."""
        self.async_on_remove(
            async_dispatcher_connect(
                self.hass,
                f"{CAMERA_UPDATED}-{self._camera.mac}",
                self.handle_camera_update,
            )
        )

    @property
    def name(self) -> str:
        """Return the entity name."""
        return f"{self._camera.nickname} Battery"

    @property
    def unique_id(self):
        """Unique ID of the sensor."""
        return f"{self._camera.nickname}.battery"

    @property
    def device_info(self):
        """Return the device info."""
        return {
            "identifiers": {(DOMAIN, self._camera.mac)},
            "connections": {
                (
                    dr.CONNECTION_NETWORK_MAC,
                    self._camera.mac,
                )
            },
            "name": self._camera.nickname,
            "model": self._camera.product_model,
            "manufacturer": "WyzeLabs",
        }

    @property
    def extra_state_attributes(self):
        """Return device attributes of the entity."""
        return {
            ATTR_ATTRIBUTION: ATTRIBUTION,
            "device model": f"{self._camera.product_model}.battery",
        }

    @property
    def native_value(self):
        """Return the value of the sensor."""
        return self._camera.device_params.get("electricity")


class WyzePlugEnergySensor(RestoreSensor):
    """Respresents an Outdoor Plug Total Energy Sensor."""

    _attr_device_class = SensorDeviceClass.ENERGY
    _attr_native_unit_of_measurement = UnitOfEnergy.KILO_WATT_HOUR
    _attr_state_class = SensorStateClass.TOTAL_INCREASING
    _attr_suggested_display_precision = 3
    _attr_should_poll = False
    _attr_name = "Total Energy Usage"
    _previous_hour = None
    _previous_value = None
    _past_hours_previous_value = None
    _current_value = 0
    _past_hours_value = 0
    _hourly_energy_usage_added = 0

    def __init__(
        self, switch: Switch, switch_usage_service: SwitchUsageService
    ) -> None:
        """Initialize an energy sensor."""
        self._switch = switch
        self._switch_usage_service = switch_usage_service
        self._switch.usage_history = None  # type: ignore[attr-defined]

    @property
    def unique_id(self):
        """Get the unique ID of the sensor."""
        return f"{self._switch.nickname}.energy-{self._switch.mac}"

    @property
    def device_info(self):
        """Return the device info."""
        return {
            "identifiers": {(DOMAIN, self._switch.mac)},
            "name": self._switch.nickname,
        }

    def update_energy(self):
        """Update the energy sensor."""
        _now = int(datetime.datetime.now(datetime.UTC).hour)
        self._hourly_energy_usage_added = 0

        if (
            self._switch.usage_history and len(self._switch.usage_history) > 0
        ):  # Confirm there is data
            _raw_data = self._switch.usage_history
            _LOGGER.debug(_raw_data)
            _current_day_list = json.loads(_raw_data[0]["data"])
            if _now == 0:  # Handle rolling to the next UTC day
                self._past_hours_value = _current_day_list[23] / 1000
                if len(_raw_data) > 1:  # New Day's value
                    _next_day_list = json.loads(_raw_data[1]["data"])
                    self._current_value = _next_day_list[_now] / 1000
                else:
                    self._current_value = 0
            else:
                self._past_hours_value = _current_day_list[_now - 1] / 1000
                self._current_value = _current_day_list[_now] / 1000

            # Set inital values to current values on startup.
            # Has to be done after we check for current or next UTC day
            if self._previous_hour is None:
                self._previous_hour = _now
            if self._past_hours_previous_value is None:
                self._past_hours_previous_value = self._past_hours_value
            if self._previous_value is None:
                self._previous_value = self._current_value

            if _now != self._previous_hour:  # New Hour
                if self._past_hours_value > self._previous_value:
                    self._hourly_energy_usage_added = (
                        self._past_hours_value - self._previous_value
                    )
                self._hourly_energy_usage_added += self._current_value
                self._previous_value = self._current_value
                self._previous_hour = _now
                self._past_hours_previous_value = self._past_hours_value

            else:  # Current Hour
                if self._current_value > self._previous_value:
                    self._hourly_energy_usage_added += round(
                        self._current_value - self._previous_value, 3
                    )
                    self._previous_value = self._current_value

                if self._past_hours_value > self._past_hours_previous_value:
                    self._hourly_energy_usage_added += round(
                        self._past_hours_value - self._past_hours_previous_value, 3
                    )
                    self._past_hours_previous_value = self._past_hours_value

            _LOGGER.debug(
                "Total Value Added to device %s is %s",
                self._switch.mac,
                self._hourly_energy_usage_added,
            )

        return self._hourly_energy_usage_added

    @callback
    def async_update_callback(self, switch: Switch):
        """Update the sensor's state."""
        self._switch = switch
        self.update_energy()
        self._attr_native_value = (
            cast("float", self._attr_native_value) + self._hourly_energy_usage_added
        )
        self.async_write_ha_state()

    @callback
    def reset_energy_use(self, switch: Switch):
        """Reset the Energy Usage."""
        _LOGGER.debug("Resetting Usage of %s to 0", self._switch.nickname)
        self._switch = switch
        self._attr_native_value = 0
        self.async_write_ha_state()

    async def async_added_to_hass(self) -> None:
        """Register Updater for the sensor and get previous data."""
        state = await self.async_get_last_sensor_data()
        if state:
            self._attr_native_value = state.native_value
        else:
            self._attr_native_value = 0
        self._switch.callback_function = self.async_update_callback
        self._switch_usage_service.register_updater(
            self._switch, 120
        )  # Every 2 minutes seems to work fine, probably could be longer
        await self._switch_usage_service.start_update_manager()

        self.async_on_remove(
            async_dispatcher_connect(
                self.hass,
                f"{RESET_BUTTON_PRESSED}-{self._switch.mac}",
                self.reset_energy_use,
            )
        )

    async def async_will_remove_from_hass(self) -> None:
        """Remove updater."""
        self._switch_usage_service.unregister_updater(self._switch)


class WyzePlugDailyEnergySensor(RestoreSensor):
    """Respresents an Outdoor Plug Daily Energy Sensor."""

    _attr_device_class = SensorDeviceClass.ENERGY
    _attr_native_unit_of_measurement = UnitOfEnergy.KILO_WATT_HOUR
    _attr_state_class = SensorStateClass.TOTAL_INCREASING
    _attr_suggested_display_precision = 3
    _attr_name = "Daily Energy Usage"

    def __init__(self, switch: Switch) -> None:
        """Initialize a daily energy sensor."""
        self._switch = switch

    @property
    def unique_id(self):
        """Get the unique ID of the sensor."""
        return f"{self._switch.nickname}.daily_energy-{self._switch.mac}"

    @property
    def should_poll(self) -> bool:
        """No polling needed."""
        return False

    @property
    def device_info(self):
        """Return the device info."""
        return {
            "identifiers": {(DOMAIN, self._switch.mac)},
            "name": self._switch.nickname,
        }

    @callback
    def _update_daily_sensor(self, event):
        """Update the sensor when the total sensor updates."""
        event_data = event.data
        new_state = event_data["new_state"]
        old_state = event_data["old_state"]

        if not old_state or not new_state:
            return

        updated_energy = float(new_state.state) - float(old_state.state)
        self._attr_native_value = (
            cast("float", self._attr_native_value) + updated_energy
        )
        self.async_write_ha_state()

    async def _async_reset_at_midnight(self, now: datetime.datetime) -> None:
        """Reset the daily sensor."""
        self._attr_native_value = 0
        _LOGGER.debug("Resetting daily energy sensor %s to 0", self._switch.mac)
        self.async_write_ha_state()

    async def async_added_to_hass(self) -> None:
        """Get previous data and add listeners."""

        state = await self.async_get_last_sensor_data()
        if state:
            self._attr_native_value = state.native_value
        else:
            self._attr_native_value = 0

        registry = er.async_get(self.hass)
        entity_id_total_sensor = registry.async_get_entity_id(
            "sensor", DOMAIN, f"{self._switch.nickname}.energy-{self._switch.mac}"
        )

        if entity_id_total_sensor is not None:
            self.async_on_remove(
                async_track_state_change_event(
                    self.hass, [entity_id_total_sensor], self._update_daily_sensor
                )
            )

        self.async_on_remove(
            async_track_time_change(
                self.hass, self._async_reset_at_midnight, hour=0, minute=0, second=0
            )
        )


class WyzeIrrigationBaseSensor(SensorEntity):
    """Base class for Wyze Irrigation sensors."""

    _attr_has_entity_name = True
    _attr_should_poll = False

    def __init__(
        self, irrigation_service: IrrigationService, irrigation: Irrigation
    ) -> None:
        """Initialize the irrigation base sensor."""
        self._irrigation_service = irrigation_service
        self._device = irrigation

    @property
    def device_info(self) -> DeviceInfo:
        """Return device information about this entity."""
        return DeviceInfo(
            identifiers={(DOMAIN, self._device.mac)},
            name=self._device.nickname,
            manufacturer="WyzeLabs",
            model=self._device.product_model,
            serial_number=self._device.sn,
            connections={(dr.CONNECTION_NETWORK_MAC, self._device.mac)},
        )

    @callback
    def async_update_callback(self, irrigation: Irrigation) -> None:
        """Update the irrigation's state."""
        self._device = irrigation
        self.async_schedule_update_ha_state()

    async def async_added_to_hass(self) -> None:
        """Subscribe to updates."""
        self._device.callback_function = self.async_update_callback
        self._irrigation_service.register_updater(self._device, 30)
        await self._irrigation_service.start_update_manager()
        return await super().async_added_to_hass()

    async def async_will_remove_from_hass(self) -> None:
        """Clean up when removed."""
        self._irrigation_service.unregister_updater(self._device)


class WyzeIrrigationRSSI(WyzeIrrigationBaseSensor):
    """Representation of a Wyze Irrigation RSSI sensor."""

    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_entity_registry_enabled_default = False

    @property
    def name(self) -> str:
        """Return the name of the sensor."""
        return "RSSI"

    @property
    def unique_id(self) -> str:
        """Return a unique ID for the sensor."""
        return f"{self._device.mac}-rssi"

    @property
    def native_value(self) -> int:
        """Return the RSSI value."""
        return self._device.RSSI

    @property
    def native_unit_of_measurement(self) -> str:
        """Return the unit of measurement."""
        return "dBm"


class WyzeIrrigationIP(WyzeIrrigationBaseSensor):
    """Representation of a Wyze Irrigation IP sensor."""

    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_entity_registry_enabled_default = False

    @property
    def name(self) -> str:
        """Return the name of the sensor."""
        return "IP Address"

    @property
    def unique_id(self) -> str:
        """Return a unique ID for the sensor."""
        return f"{self._device.mac}-ip"

    @property
    def native_value(self) -> str | None:
        """Return the IP address."""
        return self._device.IP


class WyzeIrrigationSSID(WyzeIrrigationBaseSensor):
    """Representation of a Wyze Irrigation SSID sensor."""

    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_entity_registry_enabled_default = False

    @property
    def name(self) -> str:
        """Return the name of the sensor."""
        return "SSID"

    @property
    def unique_id(self) -> str:
        """Return a unique ID for the sensor."""
        return f"{self._device.mac}-ssid"

    @property
    def native_value(self) -> str | None:
        """Return the SSID."""
        return self._device.ssid


class WyzeAirPurifierAirQualitySensor(SensorEntity):
    """Base class for Wyze Air Purifier air quality sensors."""

    _attr_attribution = ATTRIBUTION
    _attr_device_class = SensorDeviceClass.AQI
    _attr_has_entity_name = True
    _attr_should_poll = False
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_suggested_display_precision = 0

    def __init__(
        self,
        air_purifier: AirPurifier,
    ) -> None:
        """Initialize the AQI sensor."""
        self._air_purifier = air_purifier

    @property
    def device_info(self) -> DeviceInfo:
        """Return device information about this entity."""
        device_info = DeviceInfo(
            identifiers={(DOMAIN, self._air_purifier.mac)},
            name=self._air_purifier.nickname,
            manufacturer="WyzeLabs",
            model=self._air_purifier.product_model,
        )
        if self._air_purifier.app_version:
            device_info["sw_version"] = self._air_purifier.app_version
        if self._air_purifier.sn:
            device_info["serial_number"] = self._air_purifier.sn
        if self._air_purifier.wifi_mac:
            device_info["connections"] = {
                (dr.CONNECTION_NETWORK_MAC, self._air_purifier.wifi_mac)
            }
        return device_info

    @property
    def available(self) -> bool:
        """Return the connection status of this sensor."""
        return self._air_purifier.available

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return device attributes of the entity."""
        return {
            ATTR_ATTRIBUTION: ATTRIBUTION,
            "device model": self._air_purifier.product_model,
        }

    @callback
    def handle_air_purifier_update(self, air_purifier: AirPurifier) -> None:
        """Handle air purifier updates."""
        self._air_purifier = air_purifier
        self.async_write_ha_state()

    async def async_added_to_hass(self) -> None:
        """Add listener on startup."""
        self.async_on_remove(
            async_dispatcher_connect(
                self.hass,
                f"{AIR_PURIFIER_UPDATED}-{self._air_purifier.mac}",
                self.handle_air_purifier_update,
            )
        )


class WyzeAirPurifierAQISensor(WyzeAirPurifierAirQualitySensor):
    """Representation of a Wyze Air Purifier current AQI sensor."""

    _attr_name = "Current AQI"

    def __init__(
        self,
        air_purifier: AirPurifier,
    ) -> None:
        """Initialize the current AQI sensor."""
        super().__init__(air_purifier)
        self._attr_unique_id = f"{self._air_purifier.mac}-aqi"

    @property
    def native_value(self) -> int | None:
        """Return the current AQI value."""
        return self._air_purifier.aqi


class WyzeAirPurifierHourlyMaxAQISensor(WyzeAirPurifierAirQualitySensor):
    """Representation of a Wyze Air Purifier hourly max AQI sensor."""

    _attr_name = "Hourly Max AQI"

    def __init__(
        self,
        air_purifier: AirPurifier,
    ) -> None:
        """Initialize the hourly max AQI sensor."""
        super().__init__(air_purifier)
        self._attr_unique_id = f"{self._air_purifier.mac}-hourly-max-aqi"

    @property
    def native_value(self) -> int | None:
        """Return the hourly max AQI value."""
        return self._air_purifier.max_hourly_aqi

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return device attributes of the entity."""
        attributes = super().extra_state_attributes
        attributes.update(
            {
                "hour_start": self._timestamp_attribute(
                    self._air_purifier.max_hourly_aqi_start_time
                ),
                "hour_end": self._timestamp_attribute(
                    self._air_purifier.max_hourly_aqi_start_time,
                    offset=datetime.timedelta(hours=1),
                ),
                "sampled_until": self._timestamp_attribute(
                    self._air_purifier.max_hourly_aqi_end_time
                ),
            }
        )
        return attributes

    @staticmethod
    def _timestamp_attribute(
        timestamp: int | None, offset: datetime.timedelta | None = None
    ) -> str | None:
        """Return an ISO formatted timestamp attribute."""
        if timestamp is None:
            return None

        value = datetime.datetime.fromtimestamp(timestamp, datetime.UTC)
        if offset is not None:
            value += offset
        return value.isoformat()


class WyzeVacuumLastCleanSensor(SensorEntity):
    """Base class for sensors describing the vacuum's most recent cleaning run.

    The vacuum's live `cleanSize` and `cleanTime` reset when it docks, so the
    completed-run figures come from the cleaning history rather than device state.
    """

    _attr_attribution = ATTRIBUTION
    _attr_has_entity_name = True
    _attr_should_poll = True

    def __init__(self, vacuum_service: VacuumService, vacuum: Vacuum) -> None:
        """Initialize the sensor."""
        self._vacuum_service = vacuum_service
        self._vacuum = vacuum
        self._record: dict[str, Any] | None = None

    @property
    def device_info(self) -> DeviceInfo:
        """Return device information about this entity."""
        return DeviceInfo(
            identifiers={(DOMAIN, self._vacuum.mac)},
            name=self._vacuum.nickname,
            manufacturer="WyzeLabs",
            model=self._vacuum.product_model,
        )

    async def async_update(self) -> None:
        """Fetch the most recent cleaning record."""
        self._record = await self._vacuum_service.get_last_clean(self._vacuum)


class WyzeVacuumLastCleanSizeSensor(WyzeVacuumLastCleanSensor):
    """How much the vacuum covered on its most recent cleaning run.

    Wyze publishes `cleanSize` without stating a unit, and nothing in the API
    identifies one, so the raw figure is reported and carries no unit or device
    class. It is comparable between runs, which is what it is useful for.
    """

    _attr_translation_key = "last_clean_size"
    _attr_name = "Last clean size"
    _attr_state_class = SensorStateClass.MEASUREMENT

    def __init__(self, vacuum_service: VacuumService, vacuum: Vacuum) -> None:
        """Initialize the sensor."""
        super().__init__(vacuum_service, vacuum)
        self._attr_unique_id = f"{vacuum.mac}-last-clean-size"

    @property
    def native_value(self) -> int | None:
        """Return the run's clean size."""
        return self._record.get("cleanSize") if self._record else None

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return how the run was started and what kind of run it was."""
        if not self._record:
            return {}
        return {
            "clean_type": self._record.get("cleanTypeText"),
            "launch_type": self._record.get("launchTypeText"),
        }


class WyzeVacuumLastCleanDurationSensor(WyzeVacuumLastCleanSensor):
    """How long the vacuum's most recent cleaning run took."""

    _attr_translation_key = "last_clean_duration"
    _attr_name = "Last clean duration"
    _attr_native_unit_of_measurement = UnitOfTime.MINUTES
    _attr_device_class = SensorDeviceClass.DURATION
    _attr_state_class = SensorStateClass.MEASUREMENT

    def __init__(self, vacuum_service: VacuumService, vacuum: Vacuum) -> None:
        """Initialize the sensor."""
        super().__init__(vacuum_service, vacuum)
        self._attr_unique_id = f"{vacuum.mac}-last-clean-duration"

    @property
    def native_value(self) -> int | None:
        """Return the run duration in minutes."""
        return self._record.get("cleanTime") if self._record else None


class WyzeVacuumLastCleanFinishedSensor(WyzeVacuumLastCleanSensor):
    """When the vacuum's most recent cleaning run finished."""

    _attr_translation_key = "last_clean_finished"
    _attr_name = "Last clean finished"
    _attr_device_class = SensorDeviceClass.TIMESTAMP

    def __init__(self, vacuum_service: VacuumService, vacuum: Vacuum) -> None:
        """Initialize the sensor."""
        super().__init__(vacuum_service, vacuum)
        self._attr_unique_id = f"{vacuum.mac}-last-clean-finished"

    @property
    def native_value(self) -> datetime.datetime | None:
        """Return the run's completion time."""
        if not self._record:
            return None
        created = self._record.get("create_time")
        if created is None:
            return None
        return datetime.datetime.fromtimestamp(created / 1000, tz=datetime.UTC)
