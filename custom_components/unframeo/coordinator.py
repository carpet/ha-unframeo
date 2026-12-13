"""Coordinators: the app's status every minute, each frame's info hourly."""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime, timedelta
import logging
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.update_coordinator import (
    DataUpdateCoordinator,
    UpdateFailed,
)

from .api import CannotConnect, InvalidAuth, UnframeoApi, UnframeoApiError
from .const import (
    CONF_INFO_INTERVAL,
    DEFAULT_INFO_INTERVAL,
    DOMAIN,
    STATUS_INTERVAL,
)
from .slots import Slots

_LOGGER = logging.getLogger(__name__)

# Errors that mean the frame itself could not be reached or would not talk.
UNREACHABLE_CODES = {"unreachable", "timeout", "unpaired_on_frame", "not_authorised"}


@dataclass(frozen=True)
class FrameState:
    reachable: bool | None = None
    reached_over: str | None = None
    last_sent: datetime | None = None
    last_photo_id: int | None = None


@dataclass
class UnframeoData:
    api: UnframeoApi
    status: StatusCoordinator
    info: InfoCoordinator
    slots: Slots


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
            return await self.api.status()
        except InvalidAuth as err:
            raise UpdateFailed(f"the app refused the API token: {err}") from err
        except UnframeoApiError as err:
            raise UpdateFailed(str(err)) from err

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
        self.async_set_updated_data(data)
