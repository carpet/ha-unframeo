"""Binary sensors for Frameo (unframeo)."""

from __future__ import annotations

from homeassistant.components.binary_sensor import (
    BinarySensorDeviceClass,
    BinarySensorEntity,
)
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN
from .coordinator import StatusCoordinator, UnframeoConfigEntry
from .entity import FrameEntity
from .platform import async_track_frames


async def async_setup_entry(
    hass: HomeAssistant,
    entry: UnframeoConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    info = entry.runtime_data.info
    status = entry.runtime_data.status
    async_track_frames(
        entry,
        async_add_entities,
        lambda frame: [
            ReachableSensor(info, frame, "reachable"),
            MayManageSensor(status, frame),
        ],
    )


class ReachableSensor(FrameEntity, BinarySensorEntity):
    """Whether the frame answered the last info poll or send."""

    _attr_device_class = BinarySensorDeviceClass.CONNECTIVITY

    @property
    def is_on(self) -> bool | None:
        return self.frame_state.reachable


class MayManageSensor(CoordinatorEntity[StatusCoordinator], BinarySensorEntity):
    """Whether the frame lets Home Assistant delete photos, from the app's
    cache (status, every minute). Unknown until the app has learnt it."""

    _attr_has_entity_name = True
    _attr_translation_key = "may_manage_photos"
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, coordinator: StatusCoordinator, frame: dict) -> None:
        super().__init__(coordinator)
        self._peer_id: str = frame["peer_id"]
        self._attr_unique_id = f"{frame['peer_id']}_may_manage_photos"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, frame["peer_id"])},
            name=frame["name"],
            manufacturer="Frameo",
        )

    @property
    def is_on(self) -> bool | None:
        frame = self.coordinator.frame_by_peer(self._peer_id)
        value = frame.get("may_manage") if frame else None
        return value if isinstance(value, bool) else None
