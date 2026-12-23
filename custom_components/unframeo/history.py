"""The ids of the photos Home Assistant sent, per frame, for delete_sent.

Bounded to the last MAX_SENT per frame. An id leaves the history once it is
deleted through Home Assistant, or once delete_sent finds it gone from the
frame (PLAN.md 17.2).
"""

from __future__ import annotations

from collections.abc import Iterable
from datetime import datetime
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.helpers.storage import Store

from .const import DOMAIN, SOURCE_ALL, SOURCE_AUTOMATION

STORAGE_VERSION = 1
MAX_SENT = 500


class SentHistory:
    """Stored as {peer_id: [{"id": int, "sent": iso, "slot": str | None,
    "source": "automation" | "email"}]}, oldest first. Entries written before
    0.4.0 have no source and count as automation."""

    def __init__(self, hass: HomeAssistant, entry_id: str) -> None:
        self._store: Store[dict[str, Any]] = Store(
            hass, STORAGE_VERSION, f"{DOMAIN}.{entry_id}.sent"
        )
        self._data: dict[str, list[dict[str, Any]]] = {}

    async def async_load(self) -> None:
        self._data = await self._store.async_load() or {}

    async def async_record(
        self,
        peer_id: str,
        photo_id: int,
        when: datetime,
        slot: str | None,
        *,
        source: str = SOURCE_AUTOMATION,
    ) -> None:
        items = self._data.setdefault(peer_id, [])
        items.append(
            {"id": photo_id, "sent": when.isoformat(), "slot": slot, "source": source}
        )
        del items[:-MAX_SENT]
        await self._store.async_save(self._data)

    def select(
        self,
        peer_id: str,
        *,
        before: datetime | None = None,
        slot: str | None = None,
        source: str = SOURCE_AUTOMATION,
    ) -> list[int]:
        """Ids sent before `before` (if given), to `slot` (if given), from
        `source` (automation, email or all)."""
        return [
            item["id"]
            for item in self._data.get(peer_id, [])
            if (before is None or datetime.fromisoformat(item["sent"]) < before)
            and (slot is None or item["slot"] == slot)
            and source in (SOURCE_ALL, item.get("source", SOURCE_AUTOMATION))
        ]

    async def async_forget(self, peer_id: str, ids: Iterable[int]) -> None:
        gone = set(ids)
        items = self._data.get(peer_id)
        if not items or not gone:
            return
        kept = [item for item in items if item["id"] not in gone]
        if len(kept) != len(items):
            self._data[peer_id] = kept
            await self._store.async_save(self._data)

    def forget_frames(self, paired: set[str]) -> bool:
        """Drop the history of frames no longer paired. True if any went."""
        gone = [peer for peer in self._data if peer not in paired]
        for peer in gone:
            del self._data[peer]
        return bool(gone)

    async def async_save(self) -> None:
        await self._store.async_save(self._data)

    async def async_remove(self) -> None:
        await self._store.async_remove()
