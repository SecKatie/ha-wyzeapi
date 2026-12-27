"""Config flow for Wyze Home Assistant Integration integration."""

from __future__ import annotations

import logging
from typing import Any

import probatio
from homeassistant import config_entries
from homeassistant.config_entries import ConfigEntry, ConfigFlowResult
from homeassistant.const import CONF_USERNAME, CONF_PASSWORD, CONF_ACCESS_TOKEN
from homeassistant.core import callback
from homeassistant.exceptions import HomeAssistantError
from wyzeapy import Wyzeapy, exceptions, Token

from .const import (
    DOMAIN,
    ACCESS_TOKEN,
    REFRESH_TOKEN,
    REFRESH_TIME,
    BULB_LOCAL_CONTROL,
    DEFAULT_LOCAL_CONTROL,
    KEY_ID,
    API_KEY,
)

_LOGGER = logging.getLogger(__name__)

STEP_USER_DATA_SCHEMA = probatio.Schema(
    {
        probatio.Required(CONF_USERNAME): str,
        probatio.Required(CONF_PASSWORD): str,
        probatio.Required(KEY_ID): str,
        probatio.Required(API_KEY): str,
    }
)
STEP_2FA_DATA_SCHEMA = probatio.Schema({CONF_ACCESS_TOKEN: str})


def normalize_username(username: Any) -> str:
    """Return a Wyze username in the form used to compare accounts.

    Wyze account emails are case-insensitive, and pasted values often carry
    stray whitespace, so neither should make reauth reject the right account.
    """
    return str(username or "").strip().casefold()


def mask_username(username: Any) -> str:
    """Mask an account email so the UI can identify it without exposing it."""
    value = str(username or "").strip()
    local, at, domain = value.partition("@")
    masked_local = f"{local[:2]}…" if local else "…"
    if not at:
        return masked_local
    name, dot, tld = domain.rpartition(".")
    if not dot:
        name, tld = domain, ""
    masked_domain = f"{name[:1]}…" + (f".{tld}" if tld else "")
    return f"{masked_local}@{masked_domain}"


class ConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    """Handle a config flow for Wyze Home Assistant Integration."""

    VERSION = 2

    def __init__(self) -> None:
        """Initialize."""
        self.client: Wyzeapy | None = None
        self.user_params = {}

    def _reauth_entry_or_none(self) -> ConfigEntry | None:
        """Return the config entry being reauthenticated, if it still exists."""
        entry_id = self.context.get("entry_id")
        if entry_id is None:
            return None
        return self.hass.config_entries.async_get_entry(entry_id)

    def _reauth_placeholders(self, entry: ConfigEntry) -> dict[str, str]:
        return {"account": mask_username(entry.data.get(CONF_USERNAME))}

    def _async_show_reauth_form(
        self, entry: ConfigEntry, errors: dict[str, str] | None = None
    ) -> ConfigFlowResult:
        """Show the reauth form, prefilled with the entry's stored username."""
        return self.async_show_form(
            step_id="reauth_confirm",
            data_schema=self.add_suggested_values_to_schema(
                STEP_USER_DATA_SCHEMA,
                {CONF_USERNAME: entry.data.get(CONF_USERNAME)},
            ),
            description_placeholders=self._reauth_placeholders(entry),
            errors=errors,
        )

    def _async_finish_auth(self) -> ConfigFlowResult:
        """Complete authentication for this flow's account."""
        if self.source == config_entries.SOURCE_REAUTH:
            entry = self._reauth_entry_or_none()
            if entry is None or entry.domain != DOMAIN:
                return self.async_abort(reason="reauth_entry_missing")
            stored_username = entry.data.get(CONF_USERNAME)
            if normalize_username(stored_username) != normalize_username(
                self.user_params[CONF_USERNAME]
            ):
                # Never abort here: an abort closes the dialog, clears the
                # repair and saves nothing, which looks like success.
                self.user_params = {}
                self.client = None
                return self._async_show_reauth_form(
                    entry, errors={"base": "wrong_account"}
                )
            data = dict(entry.data)
            for key in (ACCESS_TOKEN, REFRESH_TOKEN, REFRESH_TIME, CONF_PASSWORD):
                data.pop(key, None)
            self.user_params.pop(CONF_PASSWORD, None)
            # Keep the stored spelling; only case or whitespace can differ.
            self.user_params[CONF_USERNAME] = stored_username
            return self.async_update_reload_and_abort(
                entry, data=data | self.user_params
            )
        if self._async_current_entries(include_ignore=True):
            return self.async_abort(reason="already_configured")
        self.user_params.pop(CONF_PASSWORD, None)
        return self.async_create_entry(title="", data=self.user_params)

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Handle the initial step."""
        if user_input is None:
            return self.async_show_form(
                step_id="user", data_schema=STEP_USER_DATA_SCHEMA
            )

        errors, needs_2fa = await self._async_login(user_input)
        if needs_2fa:
            return await self.async_step_2fa()
        if not errors:
            return self._async_finish_auth()

        return self.async_show_form(
            step_id="user", data_schema=STEP_USER_DATA_SCHEMA, errors=errors
        )

    async def _async_login(
        self, user_input: dict[str, Any]
    ) -> tuple[dict[str, str], bool]:
        """Log in to Wyze; return (form errors, whether a 2FA code is needed).

        On success the new tokens are in user_params.
        """
        self.user_params = dict(user_input)
        if self.client is None:
            self.client = await Wyzeapy.create()

        try:
            token: Token = await self.client.login(
                user_input[CONF_USERNAME],
                user_input[KEY_ID],
                user_input[API_KEY],
                user_input[CONF_PASSWORD],
            )
        except CannotConnect:
            return {"base": "cannot_connect"}, False
        except exceptions.AccessTokenError:
            return {"base": "invalid_auth"}, False
        except exceptions.RateLimitError:
            return {"base": "rate_limited"}, False
        except exceptions.TwoFactorAuthenticationEnabled:
            return {}, True
        self.user_params[ACCESS_TOKEN] = token.access_token
        self.user_params[REFRESH_TOKEN] = token.refresh_token
        self.user_params[REFRESH_TIME] = token.refresh_time
        return {}, False

    async def async_step_2fa(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        if self.client is None:
            if self.source == config_entries.SOURCE_REAUTH:
                return await self.async_step_reauth_confirm()
            return await self.async_step_user()
        if user_input is None:
            return self.async_show_form(step_id="2fa", data_schema=STEP_2FA_DATA_SCHEMA)

        errors = {}

        try:
            token = await self.client.login_with_2fa(
                user_input[CONF_ACCESS_TOKEN],
            )
        except exceptions.LoginError:
            errors["base"] = "invalid_auth"
        except exceptions.RateLimitError:
            errors["base"] = "rate_limited"
        else:
            self.user_params[ACCESS_TOKEN] = token.access_token
            self.user_params[REFRESH_TOKEN] = token.refresh_token
            self.user_params[REFRESH_TIME] = token.refresh_time
            return self._async_finish_auth()

        return self.async_show_form(
            step_id="2fa", data_schema=STEP_2FA_DATA_SCHEMA, errors=errors
        )

    async def async_step_import(self, import_config):
        """Import a config entry from configuration.yaml."""
        return await self.async_step_user(import_config)

    async def async_step_reauth(self, entry_data=None):
        """Perform reauth upon an API authentication error."""
        entry = self._reauth_entry_or_none()
        if entry is None or entry.domain != DOMAIN:
            return self.async_abort(reason="reauth_entry_missing")
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Ask for the stored account's credentials again."""
        entry = self._reauth_entry_or_none()
        if entry is None or entry.domain != DOMAIN:
            return self.async_abort(reason="reauth_entry_missing")
        if user_input is None:
            return self._async_show_reauth_form(entry)

        # Check the account before logging in, so a wrong account costs no
        # Wyze login (Wyze rate-limits logins per network).
        if normalize_username(user_input.get(CONF_USERNAME)) != normalize_username(
            entry.data.get(CONF_USERNAME)
        ):
            return self._async_show_reauth_form(entry, errors={"base": "wrong_account"})

        errors, needs_2fa = await self._async_login(user_input)
        if needs_2fa:
            return await self.async_step_2fa()
        if not errors:
            return self._async_finish_auth()
        return self._async_show_reauth_form(entry, errors=errors)

    @staticmethod
    @callback
    def async_get_options_flow(
        config_entry: config_entries.ConfigEntry,
    ) -> OptionsFlowHandler:
        """Create the Wyze options flow."""
        return OptionsFlowHandler()


class OptionsFlowHandler(config_entries.OptionsFlow):
    """Handle an option flow for Wyze."""

    async def async_step_init(self, user_input=None):
        """Handle options flow."""
        if user_input is not None:
            return self.async_create_entry(title="", data=user_input)

        data_schema = probatio.Schema(
            {
                probatio.Optional(
                    BULB_LOCAL_CONTROL,
                    default=self.config_entry.options.get(
                        BULB_LOCAL_CONTROL, DEFAULT_LOCAL_CONTROL
                    ),
                ): bool
            }
        )
        return self.async_show_form(step_id="init", data_schema=data_schema)


class CannotConnect(HomeAssistantError):
    """Error to indicate we cannot connect."""


class InvalidAuth(HomeAssistantError):
    """Error to indicate there is invalid auth."""
