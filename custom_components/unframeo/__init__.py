"""Frameo (unframeo): send photos to a Frameo frame through the unframeo app."""

from __future__ import annotations

import asyncio
from functools import partial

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
from .const import (
    CONF_ADDRESSES,
    CONF_TOKEN,
    CONF_URL,
    CONF_USERNAME,
    DOMAIN,
    SUBENTRY_MAILBOX,
)
from .coordinator import (
    InfoCoordinator,
    PhotosCoordinator,
    StatusCoordinator,
    UnframeoConfigEntry,
    UnframeoData,
    orphan_issue_id,
)
from .email_check import is_address
from .history import SentHistory
from .mailbox_coordinator import (
    MailboxCoordinator,
    MailboxStore,
    address_issue_id,
    login_issue_id,
)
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
    _update_old_mailboxes(hass, entry)
    mailboxes = {
        sid: MailboxCoordinator(hass, entry, sub)
        for sid, sub in entry.subentries.items()
        if sub.subentry_type == SUBENTRY_MAILBOX
    }
    for mailbox in mailboxes.values():
        await mailbox.store.async_load()
    entry.runtime_data = UnframeoData(
        api=api,
        status=status,
        info=info,
        photos=photos,
        slots=slots,
        history=history,
        mailboxes=mailboxes,
    )

    # Asking each frame can take a minute or more if one is off, so these run
    # in the background rather than holding up Home Assistant's start. The
    # photo count goes second and the mailboxes last: the app runs one
    # command at a time.
    async def first_polls() -> None:
        await info.async_refresh()
        await photos.async_refresh()
        for mailbox in mailboxes.values():
            await mailbox.async_refresh()

    entry.async_create_background_task(hass, first_polls(), f"{DOMAIN} first polls")

    # A poll that failed as a whole (the app restarting, say) is asked again
    # as soon as the app answers, not at its next interval. Info first, then
    # photos: the app runs one command at a time.
    retry: list[asyncio.Task[None]] = []

    def retrying() -> bool:
        return bool(retry) and not retry[0].done()

    async def retry_failed_polls() -> None:
        if not info.last_update_success:
            await info.async_refresh()
        if not photos.last_update_success:
            await photos.async_refresh()

    @callback
    def frames_changed() -> None:
        _remove_forgotten_frames(hass, entry)
        if not status.last_update_success or retrying():
            return
        if not (info.last_update_success and photos.last_update_success):
            retry[:] = [
                entry.async_create_background_task(
                    hass, retry_failed_polls(), f"{DOMAIN} retry polls"
                )
            ]
        # Asked here only, so a change is not lost while a retry runs.
        elif photos.changed_on_page() or photos.misses_a_frame():
            photos.async_schedule_refresh()

    # After an info poll only: a send lists once its slot delete is done, and
    # a retry lists after its info poll anyway.
    @callback
    def frames_reached() -> None:
        if info.from_send or not info.last_update_success:
            return
        # The poll may have taught the app whether the frame lets HA manage
        # photos: show it now, not at the next status poll.
        entry.async_create_task(hass, status.async_request_refresh())
        if photos.last_update_success and photos.waits_for_frame(info.data):
            photos.async_schedule_refresh()

    entry.async_on_unload(status.async_add_listener(frames_changed))
    entry.async_on_unload(info.async_add_listener(frames_reached))
    entry.async_on_unload(entry.add_update_listener(_async_options_updated))
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    return True


@callback
def _update_old_mailboxes(hass: HomeAssistant, entry: UnframeoConfigEntry) -> None:
    """Mailboxes added before 0.4.0b2 have no frame's address, and settings no
    longer used. Without an address nothing is sent until the user gives one."""
    for sid, sub in list(entry.subentries.items()):
        if sub.subentry_type != SUBENTRY_MAILBOX:
            continue
        addresses = sub.data.get(CONF_ADDRESSES)
        if addresses is None:
            username = sub.data[CONF_USERNAME]
            addresses = [username.lower()] if is_address(username) else []
            data = {
                k: v
                for k, v in sub.data.items()
                if k not in ("trusted_server", "trust_mailbox")
            }
            hass.config_entries.async_update_subentry(
                entry, sub, data={**data, CONF_ADDRESSES: addresses}
            )
        if not addresses:
            ir.async_create_issue(
                hass,
                DOMAIN,
                address_issue_id(sid),
                is_fixable=False,
                severity=ir.IssueSeverity.ERROR,
                translation_key="mailbox_address",
                translation_placeholders={"mailbox": sub.title},
            )
            entry.async_on_unload(
                partial(ir.async_delete_issue, hass, DOMAIN, address_issue_id(sid))
            )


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
    for sid, sub in entry.subentries.items():
        if sub.subentry_type == SUBENTRY_MAILBOX:
            ir.async_delete_issue(hass, DOMAIN, login_issue_id(sid))
            await MailboxStore(hass, entry.entry_id, sid).async_remove()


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
        # Mailbox devices go with their subentry, not with a frame.
        peers = {
            i
            for d, i in device.identifiers
            if d == DOMAIN and not i.startswith("mailbox_")
        }
        if peers and not peers & paired:
            devices.async_update_device(
                device.id, remove_config_entry_id=entry.entry_id
            )
