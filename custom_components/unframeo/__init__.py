"""Frameo (unframeo): send photos to a Frameo frame through the unframeo app."""

from __future__ import annotations

from homeassistant.const import Platform
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import (
    config_validation as cv,
    device_registry as dr,
    issue_registry as ir,
)
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.typing import ConfigType

from .api import UnframeoApi
from .const import CONF_TOKEN, CONF_URL, DOMAIN
from .coordinator import (
    InfoCoordinator,
    PhotosCoordinator,
    StatusCoordinator,
    UnframeoConfigEntry,
    UnframeoData,
    orphan_issue_id,
)
from .history import SentHistory
from .services import async_setup_services
from .slots import Slots

PLATFORMS = [Platform.BINARY_SENSOR, Platform.SENSOR]
CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    async_setup_services(hass)
    return True


async def async_setup_entry(hass: HomeAssistant, entry: UnframeoConfigEntry) -> bool:
    api = UnframeoApi(
        async_get_clientsession(hass), entry.data[CONF_URL], entry.data[CONF_TOKEN]
    )
    status = StatusCoordinator(hass, entry, api)
    await status.async_config_entry_first_refresh()
    info = InfoCoordinator(hass, entry, api, status)
    photos = PhotosCoordinator(hass, entry, api, status)
    history = SentHistory(hass, entry.entry_id)
    await history.async_load()
    slots = Slots(hass, entry.entry_id, on_deleted=history.async_forget)
    await slots.async_load()
    entry.runtime_data = UnframeoData(
        api=api,
        status=status,
        info=info,
        photos=photos,
        slots=slots,
        history=history,
    )

    # Asking each frame can take a minute or more if one is off, so these run
    # in the background rather than holding up Home Assistant's start. The
    # photo count goes second: the app runs one command at a time.
    async def first_polls() -> None:
        await info.async_refresh()
        await photos.async_refresh()

    entry.async_create_background_task(hass, first_polls(), f"{DOMAIN} first polls")

    @callback
    def frames_changed() -> None:
        _remove_forgotten_frames(hass, entry)
        if photos.misses_a_frame():
            photos.async_schedule_refresh()

    entry.async_on_unload(status.async_add_listener(frames_changed))
    entry.async_on_unload(entry.add_update_listener(_async_options_updated))
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    return True


async def async_unload_entry(hass: HomeAssistant, entry: UnframeoConfigEntry) -> bool:
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)


async def async_remove_entry(hass: HomeAssistant, entry: UnframeoConfigEntry) -> None:
    """Removed by hand or by the repair: leave nothing behind."""
    ir.async_delete_issue(hass, DOMAIN, orphan_issue_id(entry.entry_id))
    await SentHistory(hass, entry.entry_id).async_remove()
    slots = Slots(hass, entry.entry_id)
    await slots.async_load()
    slots.clear_all_issues()
    await slots.async_remove()


async def _async_options_updated(
    hass: HomeAssistant, entry: UnframeoConfigEntry
) -> None:
    await hass.config_entries.async_reload(entry.entry_id)


@callback
def _remove_forgotten_frames(hass: HomeAssistant, entry: UnframeoConfigEntry) -> None:
    status = entry.runtime_data.status
    if not status.last_update_success:
        return  # an unreachable app says nothing about which frames exist
    paired = {f["peer_id"] for f in status.frames()}
    entry.runtime_data.slots.forget_frames(paired)
    history = entry.runtime_data.history
    if history.forget_frames(paired):
        hass.async_create_task(history.async_save())
    devices = dr.async_get(hass)
    for device in dr.async_entries_for_config_entry(devices, entry.entry_id):
        peers = {i for d, i in device.identifiers if d == DOMAIN}
        if peers and not peers & paired:
            devices.async_update_device(
                device.id, remove_config_entry_id=entry.entry_id
            )
