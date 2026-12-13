"""Sensors for Frameo (unframeo)."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from homeassistant.components.sensor import (
    RestoreSensor,
    SensorDeviceClass,
    SensorEntity,
)
from homeassistant.const import EntityCategory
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
        lambda frame: [
            LastSentSensor(info, frame, "last_sent"),
            ReachedOverSensor(info, frame, "reached_over"),
        ],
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
