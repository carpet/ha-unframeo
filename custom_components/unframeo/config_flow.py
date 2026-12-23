"""Config flow for Frameo (unframeo)."""

from __future__ import annotations

from dataclasses import dataclass
from email import policy
from email.message import EmailMessage
from email.parser import BytesParser
from email.utils import parseaddr
import logging
import re
from typing import Any

from homeassistant.config_entries import (
    ConfigEntry,
    ConfigEntryState,
    ConfigFlow,
    ConfigFlowResult,
    ConfigSubentryFlow,
    OptionsFlow,
    SubentryFlowResult,
)
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.selector import (
    SelectOptionDict,
    SelectSelector,
    SelectSelectorConfig,
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)
from homeassistant.helpers.service_info.hassio import HassioServiceInfo
import voluptuous as vol

from .api import CannotConnect, InvalidAuth, UnframeoApi, UnframeoApiError
from .const import (
    CONF_CAPTION_SUBJECT,
    CONF_CHECK_INTERVAL,
    CONF_DAILY_CAP,
    CONF_FOLDER,
    CONF_FRAME,
    CONF_INFO_INTERVAL,
    CONF_MOVE_TO,
    CONF_PASSWORD,
    CONF_PORT,
    CONF_SENDERS,
    CONF_SERVER,
    CONF_TOKEN,
    CONF_TRUST_MAILBOX,
    CONF_TRUSTED_SERVER,
    CONF_URL,
    CONF_USERNAME,
    DEFAULT_CHECK_INTERVAL,
    DEFAULT_DAILY_CAP,
    DEFAULT_FOLDER,
    DEFAULT_INFO_INTERVAL,
    DEFAULT_PORT,
    DEFAULT_URL,
    DOMAIN,
    SUBENTRY_MAILBOX,
)
from .email_check import newest_server, sender_address
from .mailbox import Mailbox, MailboxAuthError, MailboxError, MailboxFolderError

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

    @classmethod
    @callback
    def async_get_supported_subentry_types(
        cls, config_entry: ConfigEntry
    ) -> dict[str, type[ConfigSubentryFlow]]:
        return {SUBENTRY_MAILBOX: MailboxFlow}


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


@dataclass(frozen=True)
class Detected:
    """The trusted server name found in the newest email, and what to show
    of that email so the user can tell whether it is their own."""

    server: str = ""
    sender: str = ""
    subject: str = ""
    date: str = ""


def _header_text(msg: EmailMessage, name: str) -> str:
    """A header for display, or "" if it is missing or cannot be read."""
    try:
        return " ".join(str(msg.get(name) or "").split())[:100]
    except Exception:
        return ""


def _shown(text: str) -> str:
    """Text a stranger may have written, for a form that renders Markdown."""
    return re.sub(r"([!-/:-@\[-`{-~])", r"\\\1", text) or "-"


def _try_mailbox(data: dict[str, Any], *, detect: bool) -> Detected:
    """Log in and select the folder (blocking). With `detect`, look for the
    authserv-id in the newest email's topmost Authentication-Results header
    (PLAN.md 20.9, 3)."""
    box = Mailbox(
        data[CONF_SERVER],
        data[CONF_PORT],
        data[CONF_USERNAME],
        data[CONF_PASSWORD],
        data[CONF_FOLDER],
    )
    box.open()
    try:
        if not detect or (uid := box.newest()) is None:
            return Detected()
        head = box.header(uid)
    finally:
        box.close()
    msg = BytesParser(policy=policy.default).parsebytes(head.raw, headersonly=True)
    server = newest_server(msg)
    return Detected(
        "" if "=" in server else server,
        sender_address(msg) or "",
        _header_text(msg, "Subject"),
        _header_text(msg, "Date"),
    )


def _senders(value: list[str]) -> list[str] | None:
    """The allowed addresses, lowercased; None if one is not an address."""
    out: list[str] = []
    for item in value:
        address = parseaddr(item.strip())[1].lower()
        if not address or "@" not in address or " " in address:
            return None
        if address not in out:
            out.append(address)
    return out or None


async def _check_mailbox(
    hass: HomeAssistant, data: dict[str, Any], *, detect: bool = False
) -> tuple[str | None, Detected]:
    """(error key or None, detected trusted server)."""
    try:
        detected = await hass.async_add_executor_job(
            lambda: _try_mailbox(data, detect=detect)
        )
    except MailboxAuthError:
        return "invalid_auth", Detected()
    except MailboxFolderError:
        return "bad_folder", Detected()
    except MailboxError:
        return "cannot_connect", Detected()
    return None, detected


def _server_error(server: str, trust: bool) -> str | None:
    if "=" in server:
        return "bad_trusted_server"  # a result such as spf=pass, not a name
    if not server and not trust:
        return "trusted_server_required"
    return None


class MailboxFlow(ConfigSubentryFlow):
    """Add or change a mailbox whose emailed pictures go to a frame."""

    def __init__(self) -> None:
        self._data: dict[str, Any] = {}
        self._detected = Detected()

    def _frames(self) -> list[SelectOptionDict]:
        entry = self._get_entry()
        return [
            SelectOptionDict(value=f["peer_id"], label=f["name"])
            for f in entry.runtime_data.status.frames()
        ]

    def _schema(
        self, current: dict[str, Any], *, reconfigure: bool = False
    ) -> vol.Schema:
        fields: dict[Any, Any] = {
            vol.Required(CONF_SERVER, default=current.get(CONF_SERVER, "")): str,
            vol.Required(
                CONF_PORT, default=current.get(CONF_PORT, DEFAULT_PORT)
            ): vol.All(vol.Coerce(int), vol.Range(min=1, max=65535)),
            vol.Required(CONF_USERNAME, default=current.get(CONF_USERNAME, "")): str,
            (
                vol.Optional(CONF_PASSWORD, default="")
                if reconfigure
                else vol.Required(CONF_PASSWORD)
            ): TextSelector(TextSelectorConfig(type=TextSelectorType.PASSWORD)),
            vol.Required(
                CONF_FOLDER, default=current.get(CONF_FOLDER, DEFAULT_FOLDER)
            ): str,
            vol.Required(
                CONF_FRAME, default=current.get(CONF_FRAME, vol.UNDEFINED)
            ): SelectSelector(SelectSelectorConfig(options=self._frames())),
            vol.Required(
                CONF_SENDERS, default=current.get(CONF_SENDERS, [])
            ): TextSelector(
                TextSelectorConfig(type=TextSelectorType.EMAIL, multiple=True)
            ),
        }
        if reconfigure:
            fields[
                vol.Optional(
                    CONF_TRUSTED_SERVER, default=current.get(CONF_TRUSTED_SERVER, "")
                )
            ] = str
            fields[
                vol.Required(
                    CONF_TRUST_MAILBOX, default=current.get(CONF_TRUST_MAILBOX, False)
                )
            ] = bool
        fields.update(
            {
                vol.Required(
                    CONF_CAPTION_SUBJECT,
                    default=current.get(CONF_CAPTION_SUBJECT, True),
                ): bool,
                vol.Optional(CONF_MOVE_TO, default=current.get(CONF_MOVE_TO, "")): str,
                vol.Required(
                    CONF_CHECK_INTERVAL,
                    default=current.get(CONF_CHECK_INTERVAL, DEFAULT_CHECK_INTERVAL),
                ): vol.All(vol.Coerce(int), vol.Range(min=1, max=1440)),
                vol.Required(
                    CONF_DAILY_CAP,
                    default=current.get(CONF_DAILY_CAP, DEFAULT_DAILY_CAP),
                ): vol.All(vol.Coerce(int), vol.Range(min=1, max=1000)),
            }
        )
        return vol.Schema(fields)

    def _common_errors(self, user_input: dict[str, Any]) -> str | None:
        senders = _senders(user_input.get(CONF_SENDERS) or [])
        if senders is None:
            return "bad_senders"
        user_input[CONF_SENDERS] = senders
        return None

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        if self._get_entry().state is not ConfigEntryState.LOADED:
            return self.async_abort(reason="not_loaded")
        errors: dict[str, str] = {}
        if user_input is not None:
            data = {**user_input}
            error = self._common_errors(data)
            if error is None:
                error, self._detected = await _check_mailbox(
                    self.hass, data, detect=True
                )
            if error:
                errors["base"] = error
            else:
                self._data = data
                return await self.async_step_senders()
        return self.async_show_form(
            step_id="user",
            data_schema=self.add_suggested_values_to_schema(
                self._schema({}), user_input or {}
            ),
            errors=errors,
        )

    async def async_step_senders(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            server = (user_input.get(CONF_TRUSTED_SERVER) or "").strip().lower()
            trust = bool(user_input.get(CONF_TRUST_MAILBOX))
            if error := _server_error(server, trust):
                errors["base"] = error
            else:
                data = {
                    **self._data,
                    CONF_TRUSTED_SERVER: server,
                    CONF_TRUST_MAILBOX: trust,
                }
                return self.async_create_entry(
                    title=data[CONF_USERNAME], data=data, unique_id=_unique_id(data)
                )
        schema = vol.Schema(
            {
                vol.Optional(CONF_TRUSTED_SERVER, default=self._detected.server): str,
                vol.Required(CONF_TRUST_MAILBOX, default=False): bool,
            }
        )
        return self.async_show_form(
            step_id="senders",
            data_schema=schema,
            errors=errors,
            description_placeholders={
                "detected": _shown(self._detected.server),
                "email_from": _shown(self._detected.sender),
                "email_subject": _shown(self._detected.subject),
                "email_date": _shown(self._detected.date),
            },
        )

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        entry = self._get_entry()
        subentry = self._get_reconfigure_subentry()
        current = dict(subentry.data)
        errors: dict[str, str] = {}
        if user_input is not None:
            data = {**current, **user_input}
            if not user_input.get(CONF_PASSWORD):
                data[CONF_PASSWORD] = current[CONF_PASSWORD]
            data[CONF_TRUSTED_SERVER] = (
                (data.get(CONF_TRUSTED_SERVER) or "").strip().lower()
            )
            error = self._common_errors(data)
            if error is None:
                error = _server_error(
                    data[CONF_TRUSTED_SERVER], data[CONF_TRUST_MAILBOX]
                )
            if error is None:
                error, _ = await _check_mailbox(self.hass, data)
            if error:
                errors["base"] = error
            else:
                if data == current and (
                    mailbox := entry.runtime_data.mailboxes.get(subentry.subentry_id)
                ):
                    # Nothing changed, so no reload: check now (the password
                    # may have been fixed at the provider).
                    self.hass.async_create_task(mailbox.async_request_refresh())
                return self.async_update_and_abort(
                    entry,
                    subentry,
                    data=data,
                    title=data[CONF_USERNAME],
                    unique_id=_unique_id(data),
                )
        return self.async_show_form(
            step_id="reconfigure",
            data_schema=self._schema(current, reconfigure=True),
            errors=errors,
        )


def _unique_id(data: dict[str, Any]) -> str:
    return f"{data[CONF_SERVER]}:{data[CONF_USERNAME]}:{data[CONF_FOLDER]}".lower()
