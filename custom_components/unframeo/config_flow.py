"""Config flow for Frameo (unframeo)."""

from __future__ import annotations

import logging
from typing import Any

from homeassistant.config_entries import (
    ConfigEntry,
    ConfigFlow,
    ConfigFlowResult,
    OptionsFlow,
)
from homeassistant.core import callback
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.service_info.hassio import HassioServiceInfo
import voluptuous as vol

from .api import CannotConnect, InvalidAuth, UnframeoApi, UnframeoApiError
from .const import (
    CONF_INFO_INTERVAL,
    CONF_TOKEN,
    CONF_URL,
    DEFAULT_INFO_INTERVAL,
    DEFAULT_URL,
    DOMAIN,
)

_LOGGER = logging.getLogger(__name__)
TITLE = "Frameo"


class UnframeoConfigFlow(ConfigFlow, domain=DOMAIN):
    VERSION = 1

    def __init__(self) -> None:
        self._discovered: dict[str, Any] = {}
        self._addon_name = ""

    async def _validate(self, url: str, token: str) -> dict[str, Any]:
        api = UnframeoApi(async_get_clientsession(self.hass), url, token)
        return await api.status()

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            try:
                status = await self._validate(
                    user_input[CONF_URL], user_input[CONF_TOKEN]
                )
            except InvalidAuth:
                errors["base"] = "invalid_auth"
            except CannotConnect:
                errors["base"] = "cannot_connect"
            except UnframeoApiError:
                _LOGGER.exception("Unexpected answer from the app")
                errors["base"] = "unknown"
            else:
                instance_id = status.get("instance_id")
                if not isinstance(instance_id, str) or not instance_id:
                    _LOGGER.error("%s is not the unframeo app", user_input[CONF_URL])
                    errors["base"] = "unknown"
                else:
                    await self.async_set_unique_id(instance_id)
                    self._abort_if_unique_id_configured()
                    return self.async_create_entry(
                        title=TITLE,
                        data={
                            CONF_URL: user_input[CONF_URL],
                            CONF_TOKEN: user_input[CONF_TOKEN],
                        },
                    )
        schema = vol.Schema(
            {
                vol.Required(
                    CONF_URL,
                    default=(user_input or {}).get(CONF_URL, DEFAULT_URL),
                ): str,
                vol.Required(CONF_TOKEN): str,
            }
        )
        return self.async_show_form(step_id="user", data_schema=schema, errors=errors)

    async def async_step_hassio(
        self, discovery_info: HassioServiceInfo
    ) -> ConfigFlowResult:
        config = discovery_info.config
        url = f"http://{config['host']}:{config['port']}"
        data = {CONF_URL: url, CONF_TOKEN: config["token"]}
        await self.async_set_unique_id(config["instance_id"])
        self._abort_if_unique_id_configured(updates=data)
        self._discovered = data
        self._addon_name = discovery_info.name
        self.context["title_placeholders"] = {"addon": discovery_info.name}
        return await self.async_step_hassio_confirm()

    async def async_step_hassio_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        if user_input is not None:
            try:
                await self._validate(
                    self._discovered[CONF_URL], self._discovered[CONF_TOKEN]
                )
            except UnframeoApiError as err:
                _LOGGER.warning("Cannot reach the unframeo app: %s", err)
                return self.async_abort(reason="cannot_connect")
            return self.async_create_entry(title=TITLE, data=self._discovered)
        return self.async_show_form(
            step_id="hassio_confirm",
            description_placeholders={"addon": self._addon_name},
        )

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> OptionsFlow:
        return UnframeoOptionsFlow()


class UnframeoOptionsFlow(OptionsFlow):
    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        if user_input is not None:
            return self.async_create_entry(data=user_input)
        current = self.config_entry.options.get(
            CONF_INFO_INTERVAL, DEFAULT_INFO_INTERVAL
        )
        schema = vol.Schema(
            {
                vol.Required(CONF_INFO_INTERVAL, default=current): vol.All(
                    vol.Coerce(int), vol.Range(min=5, max=1440)
                )
            }
        )
        return self.async_show_form(step_id="init", data_schema=schema)
