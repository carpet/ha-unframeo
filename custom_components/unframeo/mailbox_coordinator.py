"""A mailbox that sends its pictures to a frame: one per config subentry
(PLAN.md 20.1, R1)."""

from __future__ import annotations

from datetime import datetime, timedelta
import logging
from typing import Any

from homeassistant.config_entries import ConfigSubentry
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr, issue_registry as ir
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .const import CONF_ADDRESSES, CONF_CHECK_INTERVAL, CONF_FRAME, DOMAIN
from .coordinator import UnframeoConfigEntry
from .email_check import CheckResult, EmailCheck
from .mailbox import MailboxAuthError, MailboxError

_LOGGER = logging.getLogger(__name__)

STORAGE_VERSION = 1
KEEP = timedelta(days=90)
DAY = timedelta(hours=24)


def login_issue_id(subentry_id: str) -> str:
    return f"mailbox_login_{subentry_id}"


def address_issue_id(subentry_id: str) -> str:
    return f"mailbox_address_{subentry_id}"


class MailboxStore:
    """The emails handled, by Message-ID, and the times of recent sends:
    {"emails": {key: {"first_seen", "done", "whole", "sent": {index: id},
    "refused": {index: reason}, "tries": {index: n}, "unreachable_since"}},
    "sends": [iso]}. Kept so a picture is never sent twice (PLAN.md 20.4)."""

    def __init__(self, hass: HomeAssistant, entry_id: str, subentry_id: str) -> None:
        self._store: Store[dict[str, Any]] = Store(
            hass, STORAGE_VERSION, f"{DOMAIN}.{entry_id}.mailbox.{subentry_id}"
        )
        self.data: dict[str, Any] = {"emails": {}, "sends": []}

    async def async_load(self) -> None:
        loaded = await self._store.async_load()
        if isinstance(loaded, dict):
            self.data = {
                "emails": dict(loaded.get("emails") or {}),
                "sends": list(loaded.get("sends") or []),
            }

    async def async_save(self) -> None:
        await self._store.async_save(self.data)

    async def async_remove(self) -> None:
        await self._store.async_remove()

    def email(self, key: str, now: datetime) -> dict[str, Any]:
        record = self.data["emails"].setdefault(
            key,
            {
                "first_seen": now.isoformat(),
                "done": False,
                "sent": {},
                "tries": {},
                "unreachable_since": None,
            },
        )
        record.setdefault("refused", {})
        return record

    def record_send(self, when: datetime) -> None:
        self.data["sends"].append(when.isoformat())

    def sends_since(self, since: datetime) -> int:
        return sum(1 for t in self.data["sends"] if datetime.fromisoformat(t) > since)

    def prune(self, now: datetime) -> None:
        """Emails first seen over 90 days ago, and sends over a day ago
        (PLAN.md 20.9, 7)."""
        self.data["emails"] = {
            k: v
            for k, v in self.data["emails"].items()
            if now - datetime.fromisoformat(v["first_seen"]) <= KEEP
        }
        self.data["sends"] = [
            t for t in self.data["sends"] if now - datetime.fromisoformat(t) <= DAY
        ]


class MailboxCoordinator(DataUpdateCoordinator[CheckResult]):
    """Checks one mailbox at its interval. `reachable` is whether the last
    check that ran could log in and search; None before the first."""

    config_entry: UnframeoConfigEntry

    def __init__(
        self, hass: HomeAssistant, entry: UnframeoConfigEntry, subentry: ConfigSubentry
    ) -> None:
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=f"{DOMAIN} mailbox {subentry.title}",
            update_interval=timedelta(minutes=subentry.data[CONF_CHECK_INTERVAL]),
        )
        self.subentry = subentry
        self.store = MailboxStore(hass, entry.entry_id, subentry.subentry_id)
        self.reachable: bool | None = None
        self._warned_unpaired = False
        self._cap_warned = False

    @property
    def peer_id(self) -> str:
        return self.subentry.data[CONF_FRAME]

    async def _async_update_data(self) -> CheckResult:
        previous = self.data or CheckResult()
        if not self.subentry.data[CONF_ADDRESSES]:
            return previous  # a repair issue asks for one (__init__.py)
        status = self.config_entry.runtime_data.status
        if not status.last_update_success:
            return previous  # the app is down: the pictures could not go anyway
        frame = status.frame_by_peer(self.peer_id)
        if frame is None:
            if not self._warned_unpaired:
                _LOGGER.warning(
                    "The frame for mailbox %s is not paired: not checking it",
                    self.subentry.title,
                )
            self._warned_unpaired = True
            return previous
        self._warned_unpaired = False
        device = dr.async_get(self.hass).async_get_device_by_identifier(
            (DOMAIN, self.peer_id), self.config_entry.entry_id
        )
        check = EmailCheck(
            self.hass,
            self.config_entry,
            self.subentry,
            self.store,
            frame,
            device.id if device else None,
            cap_warned=self._cap_warned,
        )
        issue_id = login_issue_id(self.subentry.subentry_id)
        try:
            result = await check.async_run()
        except MailboxAuthError as err:
            self.reachable = False
            ir.async_create_issue(
                self.hass,
                DOMAIN,
                issue_id,
                is_fixable=False,
                severity=ir.IssueSeverity.ERROR,
                translation_key="mailbox_login",
                translation_placeholders={"mailbox": self.subentry.title},
            )
            raise UpdateFailed(f"{self.subentry.title}: {err}") from err
        except MailboxError as err:
            self.reachable = False
            raise UpdateFailed(f"{self.subentry.title}: {err}") from err
        self.reachable = True
        self._cap_warned = check.cap_reached
        ir.async_delete_issue(self.hass, DOMAIN, issue_id)
        return result if result.last_email else previous
