"""Adds entities as frames are paired."""

from __future__ import annotations

from collections.abc import Callable, Iterable

from homeassistant.core import callback
from homeassistant.helpers.entity import Entity
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .coordinator import UnframeoConfigEntry


@callback
def async_track_frames(
    entry: UnframeoConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
    make: Callable[[dict], Iterable[Entity]],
) -> None:
    status = entry.runtime_data.status
    known: set[str] = set()

    @callback
    def add_new() -> None:
        current = {f["peer_id"]: f for f in status.frames()}
        # Forgotten frames' entities go with their device (see __init__).
        known.intersection_update(current)
        new = [f for peer, f in current.items() if peer not in known]
        if not new:
            return
        known.update(f["peer_id"] for f in new)
        async_add_entities([e for f in new for e in make(f)])

    add_new()
    entry.async_on_unload(status.async_add_listener(add_new))
