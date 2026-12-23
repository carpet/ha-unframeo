"""Base entity for a paired frame."""

from __future__ import annotations

from typing import Any

from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN
from .coordinator import FrameState, InfoCoordinator, UnframeoConfigEntry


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


def mailbox_device(coordinator: Any, entry: UnframeoConfigEntry) -> DeviceInfo:
    """A mailbox has its own device, linked to its frame's. It cannot share
    the frame's: a device belongs to one subentry, and moving the frame's
    device to the mailbox would remove the frame's own entities.

    The link needs the frame's device id, so its device is registered here if
    its own entities have not done so yet. No link if it is not paired."""
    frame = entry.runtime_data.status.frame_by_peer(coordinator.peer_id)
    frame_id: str | None = None
    if frame is not None:
        frame_id = (
            dr.async_get(coordinator.hass)
            .async_get_or_create(
                config_entry_id=entry.entry_id,
                identifiers={(DOMAIN, frame["peer_id"])},
                name=frame["name"],
                manufacturer="Frameo",
            )
            .id
        )
    return DeviceInfo(
        identifiers={(DOMAIN, f"mailbox_{coordinator.subentry.subentry_id}")},
        name=coordinator.subentry.title,
        manufacturer="Frameo",
        model="Mailbox",
        via_device_id=frame_id,
    )
