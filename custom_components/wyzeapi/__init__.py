"""The Wyze Home Assistant Integration."""

from __future__ import annotations

import logging

from aiohttp.client_exceptions import ClientConnectorError
from homeassistant.config_entries import ConfigEntry, ConfigEntryNotReady, SOURCE_IMPORT
from homeassistant.const import CONF_USERNAME, CONF_PASSWORD
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.check_config import HomeAssistantConfig
from homeassistant.components import bluetooth
from wyzeapy import Wyzeapy
from wyzeapy.exceptions import AccessTokenError, RateLimitError
from wyzeapy.wyze_auth_lib import Token

from .const import (
    DOMAIN,
    CONF_CLIENT,
    HUB_SENSORS,
    ACCESS_TOKEN,
    REFRESH_TOKEN,
    REFRESH_TIME,
    WYZE_NOTIFICATION_TOGGLE,
    BULB_LOCAL_CONTROL,
    DEFAULT_LOCAL_CONTROL,
    KEY_ID,
    API_KEY,
)
from .coordinator import WyzeLockBoltCoordinator
from .hub_sensors import WyzeHubSensorCoordinator
from .token_manager import TokenManager

PLATFORMS = [
    "light",
    "switch",
    "fan",
    "lock",
    "climate",
    "alarm_control_panel",
    "sensor",
    "binary_sensor",
    "siren",
    "cover",
    "number",
    "button",
    "camera",
]  # Fixme: Re add scene
_LOGGER = logging.getLogger(__name__)

# Wyze's login rate limit lasts hours. HA's default setup backoff stops
# growing at 10 minutes, and every retry hits Wyze again.
RATE_LIMIT_RETRY_AFTER = 3600  # seconds


# noinspection PyUnusedLocal
async def async_setup(
    hass: HomeAssistant, config: HomeAssistantConfig, discovery_info=None
):
    # pylint: disable=unused-argument
    """Set up the WyzeApi domain."""
    if hass.config_entries.async_entries(DOMAIN):
        _LOGGER.debug(
            "Nothing to import from configuration.yaml, loading from Integrations",
        )
        return True

    # noinspection SpellCheckingInspection
    domainconfig = config.get(DOMAIN)
    if domainconfig is None:
        return True
    # pylint: disable=logging-not-lazy
    _LOGGER.debug(
        "Importing config information for %s from configuration.yml"
        % domainconfig[CONF_USERNAME]
    )
    if hass.config_entries.async_entries(DOMAIN):
        _LOGGER.debug("Found existing config entries")
        for entry in hass.config_entries.async_entries(DOMAIN):
            if entry:
                hass.config_entries.async_update_entry(
                    entry,
                    data=dict(entry.data),
                )
                break
    else:
        _LOGGER.debug("Creating new config entry")
        hass.async_create_task(
            hass.config_entries.flow.async_init(
                DOMAIN,
                context={"source": SOURCE_IMPORT},
                data={
                    CONF_USERNAME: domainconfig[CONF_USERNAME],
                    CONF_PASSWORD: domainconfig[CONF_PASSWORD],
                    ACCESS_TOKEN: domainconfig[ACCESS_TOKEN],
                    REFRESH_TOKEN: domainconfig[REFRESH_TOKEN],
                    REFRESH_TIME: domainconfig[REFRESH_TIME],
                    KEY_ID: domainconfig[KEY_ID],
                    API_KEY: domainconfig[API_KEY],
                },
            )
        )
    return True


async def async_migrate_entry(hass: HomeAssistant, config_entry: ConfigEntry) -> None:
    """Migrate config entry to remove stored password."""
    if config_entry.version == 1:
        _LOGGER.debug("Migrating config entry from version 1 to version 2")
        data = dict(config_entry.data)
        data.pop(CONF_PASSWORD, None)
        hass.config_entries.async_update_entry(config_entry, data=data, version=2)


# noinspection DuplicatedCode
async def async_setup_entry(hass: HomeAssistant, config_entry: ConfigEntry) -> bool:
    """Set up Wyze Home Assistant Integration from a config entry."""

    hass.data.setdefault(DOMAIN, {})

    key_id = config_entry.data.get(KEY_ID)
    api_key = config_entry.data.get(API_KEY)

    client = await Wyzeapy.create()
    token = None
    if not config_entry.data.get(ACCESS_TOKEN):
        raise ConfigEntryAuthFailed("No valid access token found, please re-login.")
    token = Token(
        config_entry.data.get(ACCESS_TOKEN),
        config_entry.data.get(REFRESH_TOKEN),
        float(config_entry.data[REFRESH_TIME]),
    )
    a_tkn_manager = TokenManager(hass, config_entry)
    client.register_for_token_callback(a_tkn_manager.token_callback)
    # Wyze errors here can still become a setup retry or reauth. Once the
    # platforms are forwarded, Home Assistant only logs their setup errors.
    try:
        await client.login(
            config_entry.data.get(CONF_USERNAME),
            key_id,
            api_key,
            token=token,
        )
        register_reauth_on_auth_failure(hass, config_entry, client)

        hass.data[DOMAIN][config_entry.entry_id] = {
            CONF_CLIENT: client,
            "key_id": KEY_ID,
            "api_key": API_KEY,
            "coordinators": {},
        }
        await setup_coordinators(hass, config_entry, client)

        # Fetch the device list before the platforms set up, so they read it
        # from wyzeapy's cache instead of each calling Wyze.
        mac_addresses = await client.unique_device_ids
        hms_service = await client.hms_service
        sensor_service = await client.sensor_service
        hass.data[DOMAIN][config_entry.entry_id][HUB_SENSORS] = (
            WyzeHubSensorCoordinator(
                hass,
                config_entry,
                sensor_service,
                await sensor_service.get_sensors(),
            )
        )
    except ClientConnectorError as e:
        raise ConfigEntryNotReady("Unable to reach Wyze due to network issues.") from e
    except RateLimitError as e:
        raise ConfigEntryNotReady(
            "Wyze is rate limiting this network; retrying in an hour.",
            retry_after=RATE_LIMIT_RETRY_AFTER,
        ) from e
    except AccessTokenError as e:
        _LOGGER.error(
            "Wyzeapi: Could not login. Please re-login through integration configuration"
        )
        _LOGGER.error(e)
        raise ConfigEntryAuthFailed("Unable to login, please re-login.") from None

    options_dict = {
        BULB_LOCAL_CONTROL: config_entry.options.get(
            BULB_LOCAL_CONTROL, DEFAULT_LOCAL_CONTROL
        )
    }
    hass.config_entries.async_update_entry(config_entry, options=options_dict)

    await hass.config_entries.async_forward_entry_setups(config_entry, PLATFORMS)

    mac_addresses.add(WYZE_NOTIFICATION_TOGGLE)

    hms_id = hms_service.hms_id
    if hms_id is not None:
        mac_addresses.add(hms_id)

    device_registry = dr.async_get(hass)
    for device in dr.async_entries_for_config_entry(
        device_registry, config_entry.entry_id
    ):
        for identifier in device.identifiers:
            # domain has to remain here. If it is removed the integration will remove all entities for not being in
            # the mac address list each boot.
            domain, mac = identifier
            if mac not in mac_addresses:
                _LOGGER.warning(
                    "%s is not in the mac_addresses list, removing the entry", mac
                )
                device_registry.async_remove_device(device.id)
    return True


def register_reauth_on_auth_failure(
    hass: HomeAssistant, config_entry: ConfigEntry, client: Wyzeapy
) -> None:
    """Start reauth when Wyze rejects the refresh token while running.

    The rejection happens inside wyzeapy's background update loops, where no
    exception reaches Home Assistant, so wyzeapy reports it through this
    callback instead. wyzeapy stops calling Wyze until the user logs in again.
    Registered after login, so a rejection during login only raises
    ConfigEntryAuthFailed above.
    """

    @callback
    def start_reauth() -> None:
        config_entry.async_start_reauth(hass)

    client.register_for_auth_failure_callback(start_reauth)
    config_entry.async_on_unload(
        lambda: client.unregister_for_auth_failure_callback(start_reauth)
    )


async def options_update_listener(hass: HomeAssistant, config_entry: ConfigEntry):
    """Handle options update."""
    _LOGGER.debug("Updated options")
    hass.config_entries.async_update_entry(
        config_entry,
        data=dict(config_entry.data),
    )
    _LOGGER.debug("Reload entry: " + config_entry.entry_id)
    await hass.config_entries.async_reload(config_entry.entry_id)


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload a config entry."""

    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)


async def setup_coordinators(
    hass: HomeAssistant, config_entry: ConfigEntry, client: Wyzeapy
):
    """Set up coordinators for Wyze devices that require Bluetooth."""
    # Check if Bluetooth is active and functioning
    if bluetooth.async_scanner_count(hass, connectable=True) == 0:
        _LOGGER.info(
            "Bluetooth is not active or no scanners available. Skipping WyzeLockBoltCoordinator setup."
        )
        return

    lock_service = await client.lock_service
    for lock in await lock_service.get_locks():
        if lock.product_model == "YD_BT1":
            coordinators = hass.data[DOMAIN][config_entry.entry_id].setdefault(
                "coordinators", {}
            )
            coordinators[lock.mac] = WyzeLockBoltCoordinator(hass, lock_service, lock)
            await coordinators[lock.mac].update_lock_info()
