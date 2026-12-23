"""Sensors for Frameo (unframeo)."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from homeassistant.components.sensor import (
    RestoreSensor,
    SensorDeviceClass,
    SensorEntity,
    SensorStateClass,
)
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN
from .coordinator import PhotoCount, PhotosCoordinator, UnframeoConfigEntry
from .entity import FrameEntity, mailbox_device
from .mailbox_coordinator import MailboxCoordinator
from .platform import async_track_frames


async def async_setup_entry(
    hass: HomeAssistant,
    entry: UnframeoConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    info = entry.runtime_data.info
    photos = entry.runtime_data.photos
    async_track_frames(
        entry,
        async_add_entities,
        lambda frame: [
            LastSentSensor(info, frame, "last_sent"),
            ReachedOverSensor(info, frame, "reached_over"),
            PhotoCountSensor(photos, frame),
        ],
    )
    for subentry_id, mailbox in entry.runtime_data.mailboxes.items():
        async_add_entities(
            [LastEmailSensor(mailbox, entry)], config_subentry_id=subentry_id
        )


class LastSentSensor(FrameEntity, RestoreSensor):
    """When Home Assistant last sent this frame a photo, with that photo's id
    as `photo_id`. Kept across restarts. Any later send overwrites both."""

    _attr_device_class = SensorDeviceClass.TIMESTAMP
    _restored: datetime | None = None
    _restored_photo_id: int | None = None

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        if (last := await self.async_get_last_sensor_data()) is not None:
            value = last.native_value
            if isinstance(value, datetime):
                self._restored = value
        # Restore sensor data keeps only the value, so the id comes from the
        # last state's attributes.
        if (state := await self.async_get_last_state()) is not None:
            photo_id = state.attributes.get("photo_id")
            if isinstance(photo_id, int) and not isinstance(photo_id, bool):
                self._restored_photo_id = photo_id

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        photo_id = self.frame_state.last_photo_id
        if photo_id is None or self.frame_state.last_sent is None:
            photo_id = self._restored_photo_id
        return {"photo_id": photo_id} if photo_id is not None else {}

    @property
    def native_value(self) -> datetime | None:
        return self.frame_state.last_sent or self._restored


class ReachedOverSensor(FrameEntity, SensorEntity):
    """How unframeo last reached the frame: the local network or the relay."""

    _attr_device_class = SensorDeviceClass.ENUM
    _attr_options = ["local", "relay"]
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    @property
    def native_value(self) -> str | None:
        return self.frame_state.reached_over


class PhotoCountSensor(CoordinatorEntity[PhotosCoordinator], SensorEntity):
    """How many photos the frame holds, all senders included, with the
    visible and hidden counts and a count per kind as attributes.
    Unavailable when the frame cannot be listed (it needs the permission to
    view photos) or the app is older than 0.3.0."""

    _attr_has_entity_name = True
    _attr_translation_key = "photos"
    _attr_state_class = SensorStateClass.MEASUREMENT

    def __init__(self, coordinator: PhotosCoordinator, frame: dict) -> None:
        super().__init__(coordinator)
        self._frame_name: str = frame["name"]
        self._attr_unique_id = f"{frame['peer_id']}_photos"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, frame["peer_id"])},
            name=frame["name"],
            manufacturer="Frameo",
        )

    @property
    def _count(self) -> PhotoCount | None:
        return (self.coordinator.data or {}).get(self._frame_name)

    @property
    def available(self) -> bool:
        return super().available and self._count is not None

    @property
    def native_value(self) -> int | None:
        count = self._count
        return count.total if count else None

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        count = self._count
        if count is None:
            return {}
        return {**count.by_kind, "visible": count.visible, "hidden": count.hidden}


class LastEmailSensor(CoordinatorEntity[MailboxCoordinator], RestoreSensor):
    """When this mailbox last sent an email's pictures, with how many were
    sent and refused. No sender or subject: those are in the unframeo_email
    event (PLAN.md 20.9, 8). Kept across restarts."""

    _attr_has_entity_name = True
    _attr_translation_key = "last_email"
    _attr_device_class = SensorDeviceClass.TIMESTAMP
    _restored: datetime | None = None
    _restored_counts: dict[str, int] | None = None

    def __init__(
        self, coordinator: MailboxCoordinator, entry: UnframeoConfigEntry
    ) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"{coordinator.subentry.subentry_id}_last_email"
        self._attr_device_info = mailbox_device(coordinator, entry)

    @property
    def available(self) -> bool:
        return True

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        last = await self.async_get_last_sensor_data()
        if last is not None and isinstance(last.native_value, datetime):
            self._restored = last.native_value
        if (state := await self.async_get_last_state()) is not None:
            counts = {
                k: v
                for k in ("sent", "refused")
                if isinstance(v := state.attributes.get(k), int)
            }
            self._restored_counts = counts or None

    @property
    def native_value(self) -> datetime | None:
        data = self.coordinator.data
        return (data.last_email if data else None) or self._restored

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        data = self.coordinator.data
        if data and data.last_email:
            return {"sent": data.sent, "refused": data.refused}
        return self._restored_counts or {}
