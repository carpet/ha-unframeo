"""Binary sensors for Frameo (unframeo)."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from homeassistant.components.binary_sensor import (
    BinarySensorDeviceClass,
    BinarySensorEntity,
)
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.restore_state import ExtraStoredData, RestoreEntity
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN
from .coordinator import StatusCoordinator, UnframeoConfigEntry
from .entity import FrameEntity, mailbox_device
from .mailbox_coordinator import MailboxCoordinator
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
    for subentry_id, mailbox in entry.runtime_data.mailboxes.items():
        async_add_entities(
            [MailboxReachableSensor(mailbox, entry)], config_subentry_id=subentry_id
        )


class ReachableSensor(FrameEntity, BinarySensorEntity):
    """Whether the frame answered the last info poll or send."""

    _attr_device_class = BinarySensorDeviceClass.CONNECTIVITY

    @property
    def is_on(self) -> bool | None:
        return self.frame_state.reachable


@dataclass
class LastAnswer(ExtraStoredData):
    """Saved even while the sensor is unavailable (the app down), when the
    state itself says nothing."""

    is_on: bool | None

    def as_dict(self) -> dict[str, Any]:
        return {"is_on": self.is_on}


class MayManageSensor(
    CoordinatorEntity[StatusCoordinator], BinarySensorEntity, RestoreEntity
):
    """Whether the frame lets Home Assistant delete photos, from the app's
    cache (status, every minute and after each frame check). The app forgets
    on a restart and learns again only when a command reaches the frame, so
    the last answer is kept (and restored) meanwhile. Unknown until the first
    answer."""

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

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        extra = await self.async_get_last_extra_data()
        saved = extra.as_dict().get("is_on") if extra is not None else None
        if isinstance(saved, bool):
            self._attr_is_on = saved
        self._read_status()

    @property
    def extra_restore_state_data(self) -> LastAnswer:
        return LastAnswer(self._attr_is_on)

    @callback
    def _handle_coordinator_update(self) -> None:
        self._read_status()
        super()._handle_coordinator_update()

    def _read_status(self) -> None:
        frame = self.coordinator.frame_by_peer(self._peer_id)
        value = frame.get("may_manage") if frame else None
        if isinstance(value, bool):
            self._attr_is_on = value


class MailboxReachableSensor(CoordinatorEntity[MailboxCoordinator], BinarySensorEntity):
    """Whether the last check of this mailbox logged in and searched. Unknown
    before the first check (it waits while the app cannot be reached)."""

    _attr_has_entity_name = True
    _attr_translation_key = "mailbox_reachable"
    _attr_device_class = BinarySensorDeviceClass.CONNECTIVITY
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(
        self, coordinator: MailboxCoordinator, entry: UnframeoConfigEntry
    ) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"{coordinator.subentry.subentry_id}_mailbox_reachable"
        self._attr_device_info = mailbox_device(coordinator, entry)

    @property
    def available(self) -> bool:
        return True

    @property
    def is_on(self) -> bool | None:
        return self.coordinator.reachable
