"""Sensors for Frameo (unframeo)."""

from __future__ import annotations

from datetime import datetime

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
    """When Home Assistant last sent this frame a photo. Kept across restarts."""

    _attr_device_class = SensorDeviceClass.TIMESTAMP
    _restored: datetime | None = None

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        if (last := await self.async_get_last_sensor_data()) is not None:
            value = last.native_value
            if isinstance(value, datetime):
                self._restored = value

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
