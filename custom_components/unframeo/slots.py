"""The replace option of unframeo.send: one photo per named slot per frame.

After a successful send the slot's previous photo is deleted. The store is
written before any delete, so a restart at any point leaves the old id either
deleted or still pending, never lost (PLAN.md 16.5).

With app 0.3.0 and later the integration chooses the new photo's id and
records it as in flight before sending. If the send fails, or Home Assistant
stops before the answer, that id joins the pending deletes: the frame may have
stored the photo even though the answer never came (PLAN.md 17.2).
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass
import logging
from typing import Any

from awesomeversion import AwesomeVersion, AwesomeVersionException
from homeassistant.core import HomeAssistant
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.storage import Store

from .api import UnframeoApi, UnframeoApiError
from .const import DOMAIN, MIN_DELETE_VERSION, MIN_PHOTOS_VERSION

_LOGGER = logging.getLogger(__name__)

STORAGE_VERSION = 1
MAX_PENDING = 20
# Send failures that come before the frame stores anything: refused by the
# app, never connected, or refused by the frame. Any other failure may have
# lost the answer after the photo was stored.
NOT_STORED_CODES = frozenset(
    {
        "bad_request",
        "busy",
        "missing_permission",
        "not_authorised",
        "not_paired",
        "too_large",
        "unauthorised",
        "unpaired_on_frame",
        "unreachable",
    }
)
OTHER_SLOT_RETRIES = 3


def app_too_old(version: Any, minimum: str = MIN_DELETE_VERSION) -> bool:
    """Whether the app predates `minimum` (by default, delete). A version
    that does not parse is not treated as old."""
    try:
        return AwesomeVersion(str(version)) < AwesomeVersion(minimum)
    except AwesomeVersionException:
        return False


def chooses_ids(version: Any) -> bool:
    """Whether the app takes a chosen photo id on send."""
    return not app_too_old(version, MIN_PHOTOS_VERSION)


def _issue_id(kind: str, peer_id: str) -> str:
    return f"{kind}_{peer_id}"


@dataclass
class Outcome:
    replaced: int | None


class Slots:
    """Slots per frame, keyed by the frame's peer id (a device id can change).

    Stored as {peer_id: {slot: {"id": int | None, "pending": [int, ...],
    "inflight": [int, ...]}}}. Stores from before 0.3.0 have no "inflight".
    """

    def __init__(
        self,
        hass: HomeAssistant,
        entry_id: str,
        on_deleted: Callable[[str, list[int]], Awaitable[None]] | None = None,
    ) -> None:
        self.hass = hass
        self._on_deleted = on_deleted
        self._store: Store[dict[str, Any]] = Store(
            hass, STORAGE_VERSION, f"{DOMAIN}.{entry_id}.slots"
        )
        self._data: dict[str, dict[str, dict[str, Any]]] = {}
        self._locks: dict[str, asyncio.Lock] = {}

    async def async_load(self) -> None:
        self._data = await self._store.async_load() or {}
        # Sends that were still waiting when Home Assistant stopped.
        changed = False
        for slots in self._data.values():
            for state in slots.values():
                if state.get("inflight"):
                    state["pending"].extend(state["inflight"])
                    changed = True
                state["inflight"] = []
        if changed:
            await self._save()

    async def _save(self) -> None:
        await self._store.async_save(self._data)

    async def async_remove(self) -> None:
        await self._store.async_remove()

    def _slot(self, peer_id: str, slot: str) -> dict[str, Any]:
        state = self._data.setdefault(peer_id, {}).setdefault(
            slot, {"id": None, "pending": []}
        )
        state.setdefault("inflight", [])
        return state

    async def async_begin(self, peer_id: str, slot: str, photo_id: int) -> None:
        """Record a chosen id before the send that uses it."""
        self._slot(peer_id, slot)["inflight"].append(photo_id)
        await self._save()

    async def async_failed(
        self, peer_id: str, slot: str, photo_id: int, frame: str, *, stored: bool
    ) -> None:
        """A send with a chosen id failed. If the frame may have stored the
        photo before the answer was lost, delete that id later."""
        state = self._slot(peer_id, slot)
        if photo_id in state["inflight"]:
            state["inflight"].remove(photo_id)
            if stored:
                state["pending"].append(photo_id)
                self._cap(state, slot, frame)
        await self._save()

    async def async_forget_ids(self, peer_id: str, ids: Iterable[int]) -> None:
        """Ids deleted by other means no longer belong to any slot."""
        gone = set(ids)
        changed = False
        for state in self._data.get(peer_id, {}).values():
            if state["id"] in gone:
                state["id"] = None
                changed = True
            kept = [i for i in state["pending"] if i not in gone]
            if len(kept) != len(state["pending"]):
                state["pending"] = kept
                changed = True
        if changed:
            await self._save()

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
        if new_id in state["inflight"]:
            state["inflight"].remove(new_id)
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
                    self._unqueue(state, photo_id)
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
            self._unqueue(state, photo_id)
            await self._save()
            if self._on_deleted:
                await self._on_deleted(peer_id, [photo_id])
        return tried, dropped

    @staticmethod
    def _unqueue(state: dict[str, Any], photo_id: int) -> None:
        # A delete by other means may have taken it out during the await.
        if photo_id in state["pending"]:
            state["pending"].remove(photo_id)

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
                len(s["pending"]) + len(s.get("inflight", [])) + (s["id"] is not None)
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

    def clear_all_issues(self) -> None:
        for peer_id in self._data:
            self._clear_issues(peer_id)

    def _clear_issues(self, peer_id: str) -> None:
        for kind in ("missing_permission", "old_app"):
            ir.async_delete_issue(self.hass, DOMAIN, _issue_id(kind, peer_id))
