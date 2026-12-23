"""Coordinators: the app's status every minute, each frame's info hourly,
each frame's photo count every 6 hours."""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
import logging
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.debounce import Debouncer
from homeassistant.helpers.update_coordinator import (
    DataUpdateCoordinator,
    UpdateFailed,
)

from .api import CannotConnect, InvalidAuth, UnframeoApi, UnframeoApiError
from .const import (
    CONF_INFO_INTERVAL,
    DEFAULT_INFO_INTERVAL,
    DOMAIN,
    MIN_PHOTOS_VERSION,
    PHOTOS_INTERVAL,
    STATUS_INTERVAL,
)
from .history import SentHistory
from .slots import Slots, app_too_old

_LOGGER = logging.getLogger(__name__)


def orphan_issue_id(entry_id: str) -> str:
    return f"orphaned_{entry_id}"


# Errors that mean the frame itself could not be reached or would not talk.
UNREACHABLE_CODES = {"unreachable", "timeout", "unpaired_on_frame", "not_authorised"}


@dataclass(frozen=True)
class FrameState:
    reachable: bool | None = None
    reached_over: str | None = None
    last_sent: datetime | None = None
    last_photo_id: int | None = None


@dataclass(frozen=True)
class PhotoCount:
    total: int
    visible: int
    hidden: int
    by_kind: dict[str, int]


@dataclass
class UnframeoData:
    api: UnframeoApi
    status: StatusCoordinator
    info: InfoCoordinator
    photos: PhotosCoordinator
    slots: Slots
    history: SentHistory
    # MailboxCoordinator per mailbox subentry id (PLAN.md 20).
    mailboxes: dict[str, Any] = field(default_factory=dict)


type UnframeoConfigEntry = ConfigEntry[UnframeoData]


class StatusCoordinator(DataUpdateCoordinator[dict[str, Any]]):
    """The app's frame list. Does not contact any frame."""

    config_entry: UnframeoConfigEntry

    def __init__(
        self, hass: HomeAssistant, entry: UnframeoConfigEntry, api: UnframeoApi
    ) -> None:
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=f"{DOMAIN} status",
            update_interval=timedelta(seconds=STATUS_INTERVAL),
        )
        self.api = api

    async def _async_update_data(self) -> dict[str, Any]:
        try:
            data = await self.api.status()
        except InvalidAuth as err:
            await self._raise_orphan_issue()
            raise UpdateFailed(f"the app refused the API token: {err}") from err
        except UnframeoApiError as err:
            raise UpdateFailed(str(err)) from err
        ir.async_delete_issue(self.hass, DOMAIN, self._issue_id)
        return data

    @property
    def _issue_id(self) -> str:
        return orphan_issue_id(self.config_entry.entry_id)

    async def _raise_orphan_issue(self) -> None:
        """The token was refused. If the app now has another instance id it
        was reinstalled and this entry points at nothing (PLAN.md 17.5)."""
        try:
            instance_id = (await self.api.instance()).get("instance_id")
        except UnframeoApiError:
            instance_id = None  # an app before 0.3.0 cannot say
        reinstalled = (
            isinstance(instance_id, str) and instance_id != self.config_entry.unique_id
        )
        ir.async_create_issue(
            self.hass,
            DOMAIN,
            self._issue_id,
            is_fixable=True,
            severity=ir.IssueSeverity.ERROR,
            translation_key="app_reinstalled" if reinstalled else "token_rejected",
            data={"entry_id": self.config_entry.entry_id},
        )

    def frames(self) -> list[dict[str, Any]]:
        return list((self.data or {}).get("frames") or [])

    def frame_by_peer(self, peer_id: str) -> dict[str, Any] | None:
        return next((f for f in self.frames() if f["peer_id"] == peer_id), None)


class InfoCoordinator(DataUpdateCoordinator[dict[str, FrameState]]):
    """Asks each paired frame for its info, hourly by default.

    A send also updates a frame's state, so there is no info call after one.
    """

    config_entry: UnframeoConfigEntry

    def __init__(
        self,
        hass: HomeAssistant,
        entry: UnframeoConfigEntry,
        api: UnframeoApi,
        status: StatusCoordinator,
    ) -> None:
        minutes = entry.options.get(CONF_INFO_INTERVAL, DEFAULT_INFO_INTERVAL)
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=f"{DOMAIN} info",
            update_interval=timedelta(minutes=minutes),
        )
        self.api = api
        self.status = status
        # True while listeners hear of a send rather than a poll.
        self.from_send = False

    async def _async_update_data(self) -> dict[str, FrameState]:
        if not self.status.last_update_success:
            raise UpdateFailed("the unframeo app cannot be reached")
        previous = self.data or {}
        states: dict[str, FrameState] = {}
        for frame in self.status.frames():
            name = frame["name"]
            prev = previous.get(name, FrameState())
            try:
                info = await self.api.info(name)
            except (CannotConnect, InvalidAuth) as err:
                raise UpdateFailed(str(err)) from err
            except UnframeoApiError as err:
                if err.code == "busy":
                    _LOGGER.debug("App busy, skipping the info poll for %s", name)
                    states[name] = prev
                elif err.code in UNREACHABLE_CODES:
                    states[name] = replace(prev, reachable=False)
                else:
                    _LOGGER.warning("Info for %s failed: %s", name, err)
                    states[name] = prev
            else:
                states[name] = replace(
                    prev, reachable=True, reached_over=info.get("reached_over")
                )
        return states

    @callback
    def record_send(
        self, frame: str, *, ok: bool, when: datetime, photo_id: int | None = None
    ) -> None:
        """Update a frame's state from a send, without asking the frame."""
        data = dict(self.data or {})
        prev = data.get(frame, FrameState())
        data[frame] = (
            replace(prev, reachable=True, last_sent=when, last_photo_id=photo_id)
            if ok
            else replace(prev, reachable=False)
        )
        self.from_send = True
        try:
            self.async_set_updated_data(data)
        finally:
            self.from_send = False


class PhotosCoordinator(DataUpdateCoordinator[dict[str, PhotoCount | None]]):
    """How many photos each frame holds, every 6 hours and shortly after each
    change Home Assistant or the app's page makes. None for a frame that could
    not be listed, asked again at each info poll that reaches it."""

    config_entry: UnframeoConfigEntry

    def __init__(
        self,
        hass: HomeAssistant,
        entry: UnframeoConfigEntry,
        api: UnframeoApi,
        status: StatusCoordinator,
    ) -> None:
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=f"{DOMAIN} photos",
            update_interval=timedelta(hours=PHOTOS_INTERVAL),
            request_refresh_debouncer=Debouncer(
                hass, _LOGGER, cooldown=10, immediate=True
            ),
        )
        self.api = api
        self.status = status
        # Setup lists the photos anyway, so a change made before it is not news.
        self.page_changed = (status.data or {}).get("photos_changed")

    async def _async_update_data(self) -> dict[str, PhotoCount | None]:
        if not self.status.last_update_success:
            raise UpdateFailed("the unframeo app cannot be reached")
        if app_too_old((self.status.data or {}).get("version"), MIN_PHOTOS_VERSION):
            return {}
        previous = self.data or {}
        counts: dict[str, PhotoCount | None] = {}
        for frame in self.status.frames():
            name = frame["name"]
            try:
                body = await self.api.photos(name)
            except (CannotConnect, InvalidAuth) as err:
                raise UpdateFailed(str(err)) from err
            except UnframeoApiError as err:
                if err.code == "busy":
                    counts[name] = previous.get(name)
                else:
                    _LOGGER.debug("Listing %s failed: %s", name, err)
                    counts[name] = None
                continue
            photos = [p for p in body.get("photos") or [] if isinstance(p, dict)]
            by_kind: dict[str, int] = {}
            for p in photos:
                kind = str(p.get("kind"))
                by_kind[kind] = by_kind.get(kind, 0) + 1
            visible = sum(1 for p in photos if p.get("visible") is True)
            counts[name] = PhotoCount(
                total=len(photos),
                visible=visible,
                hidden=len(photos) - visible,
                by_kind=by_kind,
            )
        return counts

    def misses_a_frame(self) -> bool:
        """A paired frame has no count yet: paired since the last listing, or
        the app was too old then. A frame that could not be listed is held as
        None, so it does not count as missing: waits_for_frame covers it.
        (With an app still too old the refresh this asks for returns at once,
        without a request.)"""
        if self.data is None or not self.status.last_update_success:
            return False
        return any(f["name"] not in self.data for f in self.status.frames())

    def waits_for_frame(self, frames: dict[str, FrameState] | None) -> bool:
        """A frame that was not listed last time (off, or it would not show
        its photos) is reachable now. Listing it again once per info poll also
        picks up permission given since."""
        if not self.data:
            return False
        return any(
            count is None and (frames or {}).get(name, FrameState()).reachable
            for name, count in self.data.items()
        )

    def changed_on_page(self) -> bool:
        """The app's own page deleted, hid or showed photos since this was
        last asked: the app's photos_changed time is new. None (an app that
        has not changed anything since it started, or one too old to say) is
        never a change."""
        value = (self.status.data or {}).get("photos_changed")
        previous, self.page_changed = self.page_changed, value
        return value is not None and value != previous

    @callback
    def async_schedule_refresh(self) -> None:
        """Refresh soon, after a change Home Assistant made. Debounced: the
        first change lists at once, and any more within 10 s share one listing
        at the end of that cooldown."""
        self.config_entry.async_create_background_task(
            self.hass, self.async_request_refresh(), f"{DOMAIN} photo count"
        )
