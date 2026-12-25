"""
This module handles the Wyze Home Monitoring system
"""

import logging
from datetime import timedelta
from typing import Optional, Callable, List, Any
from aiohttp import ClientError

from homeassistant.components.alarm_control_panel import (
    AlarmControlPanelState,
    AlarmControlPanelEntity,
    AlarmControlPanelEntityFeature,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import ATTR_ATTRIBUTION
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from wyzeapy import Wyzeapy, HMSService
from wyzeapy.services.hms_service import HMSMode
from wyzeapy.exceptions import (
    AccessTokenError,
    ParameterError,
    RefreshTokenError,
    UnknownApiError,
)
from .token_manager import token_exception_handler
from homeassistant.helpers.entity import DeviceInfo

from .const import DOMAIN, CONF_CLIENT

_LOGGER = logging.getLogger(__name__)
ATTRIBUTION = "Data provided by Wyze"
SCAN_INTERVAL = timedelta(seconds=15)
# Failed updates in a row before the panel shows as unavailable
MAX_FAILED_UPDATES = 3

# What wyzeapy raises when a request fails or Wyze's reply can't be used. An
# empty reply surfaces as a TypeError, and an unknown mode as a ValueError.
_REQUEST_ERRORS = (
    AccessTokenError,
    ClientError,
    KeyError,
    ParameterError,
    TimeoutError,
    TypeError,
    UnknownApiError,
    ValueError,
)


@token_exception_handler
async def async_setup_entry(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    async_add_entities: Callable[[List[Any], bool], None],
):
    """
    This function sets up the integration

    :param hass: Reference to the HomeAssistant instance
    :param config_entry: Reference to the config entry we are setting up
    :param async_add_entities:
    """

    _LOGGER.debug("""Creating new WyzeApi Home Monitoring System component""")
    client: Wyzeapy = hass.data[DOMAIN][config_entry.entry_id][CONF_CLIENT]

    hms_service = await client.hms_service
    if await hms_service.has_hms:
        async_add_entities([WyzeHomeMonitoring(hms_service)], True)


class WyzeHomeMonitoring(AlarmControlPanelEntity):
    """
    A representation of the Wyze Home Monitoring system that works for wyze
    """

    DEVICE_MODEL = "HMS"
    MANUFACTURER = "WyzeLabs"
    NAME = "Wyze Home Monitoring System"
    _attr_has_entity_name = True
    _attr_name = None
    # Wyze takes no code. Home Assistant assumes one is needed unless told
    # otherwise, and rejects arm actions that don't include it.
    _attr_code_arm_required = False

    def __init__(self, hms_service: HMSService):
        hms_id = hms_service.hms_id
        if hms_id is None:
            raise ValueError("Wyze Home Monitoring is not available for this account")
        self._attr_unique_id = hms_id
        self._hms_id = hms_id

        self._hms_service = hms_service
        # Unknown until Wyze reports it: don't claim to be disarmed.
        self._state: AlarmControlPanelState | None = None
        self._server_out_of_sync = False
        self._failed_updates = 0

    @property
    def alarm_state(self) -> AlarmControlPanelState | None:
        return self._state

    # NotImplemented Methods
    def alarm_arm_vacation(self, code: Optional[str] = None) -> None:
        raise NotImplementedError

    def alarm_arm_night(self, code: Optional[str] = None) -> None:
        raise NotImplementedError

    def alarm_trigger(self, code: Optional[str] = None) -> None:
        raise NotImplementedError

    def alarm_arm_custom_bypass(self, code: Optional[str] = None) -> None:
        raise NotImplementedError

    # Implemented Methods
    async def async_alarm_disarm(self, code: Optional[str] = None) -> None:
        """Send disarm command."""
        await self._set_mode(HMSMode.DISARMED, AlarmControlPanelState.DISARMED)

    async def async_alarm_arm_home(self, code: Optional[str] = None) -> None:
        """Send arm home command."""
        await self._set_mode(HMSMode.HOME, AlarmControlPanelState.ARMING)

    async def async_alarm_arm_away(self, code: Optional[str] = None) -> None:
        """Send arm away command."""
        await self._set_mode(HMSMode.AWAY, AlarmControlPanelState.ARMING)

    @token_exception_handler
    async def _set_mode(self, mode: HMSMode, state: AlarmControlPanelState) -> None:
        """Send a mode to Wyze, and show a state until the next update."""
        try:
            await self._hms_service.set_mode(mode)
        except RefreshTokenError:
            raise
        except _REQUEST_ERRORS as err:
            raise HomeAssistantError(
                f"Wyze did not confirm the change to {mode.value}: {err!r}"
            ) from err
        self._state = state
        self._server_out_of_sync = True

    @property
    def supported_features(self) -> AlarmControlPanelEntityFeature:
        return (
            AlarmControlPanelEntityFeature.ARM_HOME
            | AlarmControlPanelEntityFeature.ARM_AWAY
        )

    @property
    def device_info(self) -> DeviceInfo:
        return DeviceInfo(
            identifiers={(DOMAIN, self._hms_id)},
            name=self.NAME,
            manufacturer=self.MANUFACTURER,
            model=self.DEVICE_MODEL,
        )

    @property
    def extra_state_attributes(self) -> dict | None:
        """Return device attributes of the entity."""
        return {ATTR_ATTRIBUTION: ATTRIBUTION, "mac": self.unique_id}

    @token_exception_handler
    async def async_update(self) -> None:
        """Update the entity with data from the Wyze servers"""

        if self._server_out_of_sync:
            # Home Assistant updates right after an action, before Wyze has
            # applied it.
            self._server_out_of_sync = False
            return

        try:
            mode = await self._hms_service.update(self._hms_id)
        except RefreshTokenError:
            raise
        except _REQUEST_ERRORS as err:
            # Keep the last state through a brief failure.
            self._failed_updates += 1
            if self._failed_updates == MAX_FAILED_UPDATES:
                self._attr_available = False
                _LOGGER.warning("Can't read the Wyze Home Monitoring state: %r", err)
            return

        if self._failed_updates >= MAX_FAILED_UPDATES:
            _LOGGER.info("Wyze Home Monitoring state is available again")
        self._failed_updates = 0
        self._attr_available = True

        if mode is HMSMode.DISARMED:
            self._state = AlarmControlPanelState.DISARMED
        elif mode is HMSMode.AWAY:
            self._state = AlarmControlPanelState.ARMED_AWAY
        elif mode is HMSMode.HOME:
            self._state = AlarmControlPanelState.ARMED_HOME
        elif mode is HMSMode.CHANGING and self._state not in (
            AlarmControlPanelState.ARMED_AWAY,
            AlarmControlPanelState.ARMED_HOME,
        ):
            # From an armed state, Wyze doesn't say which mode comes next, so
            # that state stays until it does.
            self._state = AlarmControlPanelState.ARMING
