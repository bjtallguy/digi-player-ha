"""Config flow: a digi-playerd daemon, or a serial port this integration owns.

Either way the connection is proven before anything is stored, so a mistake is
rejected here rather than becoming a permanently broken entity.
"""

from __future__ import annotations

from typing import Any

import voluptuous as vol
from homeassistant.config_entries import (
    ConfigEntry,
    ConfigFlow,
    ConfigFlowResult,
    OptionsFlow,
)
from homeassistant.const import CONF_DEVICE, CONF_HOST, CONF_NAME, CONF_PORT, CONF_TOKEN
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.core import callback
from homeassistant.helpers.selector import (
    EntitySelector,
    EntitySelectorConfig,
    SerialPortSelector,
)

from .api import DigiPlayerAuthError, DigiPlayerClient, DigiPlayerError
from .backend import SerialBackend, load_sr250_profile
from .const import (
    COMMAND_TIMEOUT_SECONDS,
    CONF_WATCHED_PLAYER,
    DEFAULT_NAME,
    DEFAULT_PORT,
    DOMAIN,
)


class DigiPlayerConfigFlow(ConfigFlow, domain=DOMAIN):
    """Add one digi-player appliance."""

    VERSION = 1

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> OptionsFlow:
        return DigiPlayerOptionsFlow()

    @classmethod
    @callback
    def async_supports_options(cls, config_entry: ConfigEntry) -> bool:
        # Only a serial entry runs the idle timer in-process.
        return CONF_DEVICE in config_entry.data

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Ask how the amplifier is reached."""
        return self.async_show_menu(step_id="user", menu_options=["serial", "daemon"])

    async def async_step_serial(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Own a serial port, such as a Home Assistant Connect AUX-2's RS-232 port."""
        errors: dict[str, str] = {}
        if user_input is not None:
            port = user_input[CONF_DEVICE]
            # One owner per serial line.
            self._async_abort_entries_match({CONF_DEVICE: port})
            # Prove the amplifier answers on this port, through the same code
            # path the integration will run, then let go of the port again.
            profile = await self.hass.async_add_executor_job(load_sr250_profile)
            backend = SerialBackend(port, profile)
            try:
                await backend.start()
                await backend.get_state(COMMAND_TIMEOUT_SECONDS)
            except DigiPlayerError:
                errors["base"] = "no_response"
            else:
                return self.async_create_entry(
                    title=user_input[CONF_NAME], data={CONF_DEVICE: port}
                )
            finally:
                await backend.close()

        schema = vol.Schema(
            {
                vol.Required(CONF_DEVICE): SerialPortSelector(),
                vol.Optional(CONF_NAME, default=DEFAULT_NAME): str,
            }
        )
        return self.async_show_form(
            step_id="serial",
            data_schema=self.add_suggested_values_to_schema(schema, user_input or {}),
            errors=errors,
        )

    async def async_step_daemon(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Connect to digi-playerd on a Pi over its HTTP API."""
        errors: dict[str, str] = {}
        if user_input is not None:
            # Prove the daemon answers with this token before storing it, so a
            # typo surfaces here rather than as a permanently broken entity.
            client = DigiPlayerClient(
                async_get_clientsession(self.hass),
                user_input[CONF_HOST],
                user_input[CONF_PORT],
                user_input[CONF_TOKEN],
            )
            try:
                await client.get_state(COMMAND_TIMEOUT_SECONDS)
            except DigiPlayerAuthError:
                errors["base"] = "invalid_auth"
            except DigiPlayerError:
                errors["base"] = "cannot_connect"
            else:
                unique = f"{user_input[CONF_HOST]}:{user_input[CONF_PORT]}"
                await self.async_set_unique_id(unique)
                self._abort_if_unique_id_configured()
                return self.async_create_entry(
                    title=user_input.get(CONF_NAME) or unique,
                    data={
                        CONF_HOST: user_input[CONF_HOST],
                        CONF_PORT: user_input[CONF_PORT],
                        CONF_TOKEN: user_input[CONF_TOKEN],
                    },
                )

        schema = vol.Schema(
            {
                vol.Required(CONF_HOST): str,
                vol.Required(CONF_PORT, default=DEFAULT_PORT): int,
                vol.Required(CONF_TOKEN): str,
                vol.Optional(CONF_NAME, default=DEFAULT_NAME): str,
            }
        )
        return self.async_show_form(
            step_id="daemon", data_schema=schema, errors=errors
        )


class DigiPlayerOptionsFlow(OptionsFlow):
    """Choose the player whose playback drives the idle timer."""

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        if user_input is not None:
            return self.async_create_entry(data=user_input)

        schema = vol.Schema(
            {
                vol.Optional(CONF_WATCHED_PLAYER): EntitySelector(
                    EntitySelectorConfig(domain="media_player")
                ),
            }
        )
        return self.async_show_form(
            step_id="init",
            data_schema=self.add_suggested_values_to_schema(
                schema, self.config_entry.options
            ),
        )
