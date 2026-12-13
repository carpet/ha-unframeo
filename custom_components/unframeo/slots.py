"""The replace option of unframeo.send: one photo per named slot per frame.

After a successful send the slot's previous photo is deleted. The store is
written before any delete, so a restart at any point leaves the old id either
deleted or still pending, never lost (PLAN.md 16.5).
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
import logging
from typing import Any

from awesomeversion import AwesomeVersion, AwesomeVersionException
from homeassistant.core import HomeAssistant
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.storage import Store

from .api import UnframeoApi, UnframeoApiError
from .const import DOMAIN, MIN_DELETE_VERSION

_LOGGER = logging.getLogger(__name__)

STORAGE_VERSION = 1
MAX_PENDING = 20
OTHER_SLOT_RETRIES = 3


def app_too_old(version: Any) -> bool:
    """Whether the app predates delete. A version that does not parse is not
    treated as old."""
    try:
        return AwesomeVersion(str(version)) < AwesomeVersion(MIN_DELETE_VERSION)
    except AwesomeVersionException:
        return False


def _issue_id(kind: str, peer_id: str) -> str:
    return f"{kind}_{peer_id}"


@dataclass
class Outcome:
    replaced: int | None


class Slots:
    """Slots per frame, keyed by the frame's peer id (a device id can change).

    Stored as {peer_id: {slot: {"id": int | None, "pending": [int, ...]}}}.
    """

    def __init__(self, hass: HomeAssistant, entry_id: str) -> None:
        self.hass = hass
        self._store: Store[dict[str, Any]] = Store(
            hass, STORAGE_VERSION, f"{DOMAIN}.{entry_id}.slots"
        )
        self._data: dict[str, dict[str, dict[str, Any]]] = {}
        self._locks: dict[str, asyncio.Lock] = {}

    async def async_load(self) -> None:
        self._data = await self._store.async_load() or {}

    async def _save(self) -> None:
        await self._store.async_save(self._data)

    def _slot(self, peer_id: str, slot: str) -> dict[str, Any]:
        return self._data.setdefault(peer_id, {}).setdefault(
            slot, {"id": None, "pending": []}
        )

    async def async_replace(
        self,
        api: UnframeoApi,
        *,
        peer_id: str,
        frame: str,
        slot: str,
        new_id: int,
        app_version: Any,
    ) -> Outcome:
        """Record a photo sent to a slot and delete the one it replaces."""
        state = self._slot(peer_id, slot)
        # Read and written in one step with no await between, so two sends to
        # one slot at once each take out a different old id (H1).
        old = state["id"]
        state["id"] = new_id
        if app_too_old(app_version):
            # Never queued, so no drain can delete it from under us.
            if old is not None:
                _LOGGER.warning(
                    "Not deleting photo %s (slot %s on %s): the unframeo app "
                    "is older than %s",
                    old,
                    slot,
                    frame,
                    MIN_DELETE_VERSION,
                )
                self._raise_issue("old_app", peer_id, frame)
            await self._save()
            return Outcome(replaced=None)
        if old is not None:
            state["pending"].append(old)
        await self._save()

        async with self._locks.setdefault(peer_id, asyncio.Lock()):
            _, dropped = await self._drain(api, peer_id, frame, slot, limit=None)
            await self._drain_others(api, peer_id, frame, slot)
            self._cap(state, slot, frame)
            await self._save()
        # Gone from pending means deleted, by this send or one running at the
        # same time, unless it was dropped for want of permission.
        if old is None or old in state["pending"] or old in dropped:
            return Outcome(replaced=None)
        return Outcome(replaced=old)

    async def async_retry_others(
        self, api: UnframeoApi, *, peer_id: str, frame: str, app_version: Any
    ) -> None:
        """A send without a slot still drains abandoned slots a little."""
        if app_too_old(app_version) or not self._has_pending(peer_id):
            return
        async with self._locks.setdefault(peer_id, asyncio.Lock()):
            await self._drain_others(api, peer_id, frame, None)
            await self._save()

    def _has_pending(self, peer_id: str) -> bool:
        return any(s["pending"] for s in self._data.get(peer_id, {}).values())

    async def _drain_others(
        self, api: UnframeoApi, peer_id: str, frame: str, slot: str | None
    ) -> None:
        budget = OTHER_SLOT_RETRIES
        for name in list(self._data.get(peer_id, {})):
            if name == slot or budget <= 0:
                continue
            tried, _ = await self._drain(api, peer_id, frame, name, limit=budget)
            budget -= tried

    async def _drain(
        self,
        api: UnframeoApi,
        peer_id: str,
        frame: str,
        slot: str,
        *,
        limit: int | None,
    ) -> tuple[int, set[int]]:
        """Delete a slot's pending ids, oldest first, one per call (so a
        missing id is unambiguous). Stops at the first failure. Returns how
        many deletes were tried and the ids dropped without deleting."""
        state = self._slot(peer_id, slot)
        dropped: set[int] = set()
        tried = 0
        for photo_id in list(state["pending"]):
            if limit is not None and tried >= limit:
                break
            tried += 1
            try:
                await api.delete([photo_id], frame)
            except UnframeoApiError as err:
                if err.code == "missing_photo":
                    # Already gone from the frame (D3): as good as deleted.
                    _LOGGER.warning(
                        "Photo %s (slot %s on %s) was not on the frame",
                        photo_id,
                        slot,
                        frame,
                    )
                elif err.code == "missing_permission":
                    # A retry cannot help until someone allows it.
                    state["pending"].remove(photo_id)
                    dropped.add(photo_id)
                    _LOGGER.warning(
                        "Photo %s (slot %s on %s) not deleted: the frame does "
                        "not let Home Assistant delete photos",
                        photo_id,
                        slot,
                        frame,
                    )
                    self._raise_issue("missing_permission", peer_id, frame)
                    break
                else:
                    _LOGGER.warning(
                        "Photo %s (slot %s on %s) not deleted, will retry: %s",
                        photo_id,
                        slot,
                        frame,
                        err,
                    )
                    break
            else:
                self._clear_issues(peer_id)
            state["pending"].remove(photo_id)
            await self._save()
        return tried, dropped

    @staticmethod
    def _cap(state: dict[str, Any], slot: str, frame: str) -> None:
        while len(state["pending"]) > MAX_PENDING:
            dropped = state["pending"].pop(0)
            _LOGGER.warning(
                "Giving up on deleting photo %s (slot %s on %s): more than %d "
                "are waiting",
                dropped,
                slot,
                frame,
                MAX_PENDING,
            )

    def forget_frames(self, paired: set[str]) -> None:
        """Drop the slots of frames no longer paired."""
        gone = [peer for peer in self._data if peer not in paired]
        for peer in gone:
            left = sum(
                len(s["pending"]) + (s["id"] is not None)
                for s in self._data.pop(peer).values()
            )
            if left:
                _LOGGER.warning(
                    "Frame %s is no longer paired: %d photo(s) sent to its "
                    "replace slots are left undeleted on it",
                    peer,
                    left,
                )
            self._clear_issues(peer)
        if gone:
            self.hass.async_create_task(self._save())

    def _raise_issue(self, kind: str, peer_id: str, frame: str) -> None:
        ir.async_create_issue(
            self.hass,
            DOMAIN,
            _issue_id(kind, peer_id),
            is_fixable=False,
            severity=ir.IssueSeverity.WARNING,
            translation_key=kind,
            translation_placeholders={"frame": frame},
        )

    def _clear_issues(self, peer_id: str) -> None:
        for kind in ("missing_permission", "old_app"):
            ir.async_delete_issue(self.hass, DOMAIN, _issue_id(kind, peer_id))
