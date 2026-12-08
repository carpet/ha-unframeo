"""Base entity for a paired frame."""

from __future__ import annotations

from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN
from .coordinator import FrameState, InfoCoordinator


class FrameEntity(CoordinatorEntity[InfoCoordinator]):
    _attr_has_entity_name = True

    def __init__(self, coordinator: InfoCoordinator, frame: dict, key: str) -> None:
        super().__init__(coordinator)
        self.frame_name: str = frame["name"]
        self._attr_translation_key = key
        self._attr_unique_id = f"{frame['peer_id']}_{key}"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, frame["peer_id"])},
            name=frame["name"],
            manufacturer="Frameo",
        )

    @property
    def frame_state(self) -> FrameState:
        return (self.coordinator.data or {}).get(self.frame_name, FrameState())
