"""Binary sensors for Frameo (unframeo)."""

from __future__ import annotations

from homeassistant.components.binary_sensor import (
    BinarySensorDeviceClass,
    BinarySensorEntity,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .coordinator import UnframeoConfigEntry
from .entity import FrameEntity
from .platform import async_track_frames


async def async_setup_entry(
    hass: HomeAssistant,
    entry: UnframeoConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    info = entry.runtime_data.info
    async_track_frames(
        entry,
        async_add_entities,
        lambda frame: [ReachableSensor(info, frame, "reachable")],
    )


class ReachableSensor(FrameEntity, BinarySensorEntity):
    """Whether the frame answered the last info poll or send."""

    _attr_device_class = BinarySensorDeviceClass.CONNECTIVITY

    @property
    def is_on(self) -> bool | None:
        return self.frame_state.reachable
