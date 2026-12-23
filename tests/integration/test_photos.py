"""Tests for listing, hiding and showing photos, the photo count sensor, chosen
ids for replace slots, delete_sent and the orphaned-entry repair (PLAN.md 17).
Written before the code."""

from __future__ import annotations

import asyncio
from datetime import timedelta
import json
from pathlib import Path
from typing import Any
from unittest.mock import patch

from conftest import (
    PEER_ID,
    PHOTO_ID,
    FakeApp,
    error,
    photo,
    status_body,
)
from freezegun.api import FrozenDateTimeFactory
from homeassistant.components.camera import Image
from homeassistant.const import STATE_UNAVAILABLE
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import device_registry as dr, issue_registry as ir
from homeassistant.setup import async_setup_component
import pytest
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_fire_time_changed,
)
import voluptuous as vol
import yaml

from custom_components.unframeo.api import CannotConnect
from custom_components.unframeo.const import DOMAIN

JPEG = b"\xff\xd8\xff\xe0" + b"\x00\x10JFIF" + b"\x01" * 32
COMPONENT = Path(__file__).parents[2] / "custom_components" / "unframeo"
BIG_ID = 9007199254740993  # 2^53 + 1
PHONE_ID = -4611686018427387904
COUNT = "sensor.frame1_photos"


@pytest.fixture
def app(fake_app: FakeApp) -> FakeApp:
    """An app new enough for everything here, with three photos."""
    fake_app.status = status_body(version="0.3.0", may_manage=True)
    fake_app.photos = [
        photo(PHOTO_ID),
        photo(PHONE_ID, visible=False),
        photo(BIG_ID, kind="video"),
    ]
    return fake_app


async def _setup(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)


async def _call(hass: HomeAssistant, service: str, data: dict, **kwargs: Any):
    assert hass.services.has_service(DOMAIN, service)
    return await hass.services.async_call(
        DOMAIN, service, data, blocking=True, **kwargs
    )


async def _send(hass: HomeAssistant, replace: str | None = None) -> dict:
    data: dict = {"camera_entity_id": "camera.garden"}
    if replace is not None:
        data["replace"] = replace
    with patch(
        "custom_components.unframeo.services.camera.async_get_image",
        return_value=Image(content_type="image/jpeg", content=JPEG),
    ):
        return await _call(hass, "send", data, return_response=True)


def _device_id(hass: HomeAssistant, peer_id: str = PEER_ID) -> str:
    registry = dr.async_get(hass)
    (device,) = [
        d
        for e in hass.config_entries.async_entries(DOMAIN)
        for d in dr.async_entries_for_config_entry(registry, e.entry_id)
        if (DOMAIN, peer_id) in d.identifiers
    ]
    return device.id


def _slots(hass_storage: dict[str, Any], entry: MockConfigEntry) -> dict:
    return hass_storage[f"{DOMAIN}.{entry.entry_id}.slots"]["data"][PEER_ID]


def _sent(hass_storage: dict[str, Any], entry: MockConfigEntry) -> list[dict]:
    return hass_storage[f"{DOMAIN}.{entry.entry_id}.sent"]["data"][PEER_ID]


# list_photos


async def test_list_photos(
    hass: HomeAssistant, app: FakeApp, entry: MockConfigEntry
) -> None:
    await _setup(hass, entry)
    response = await _call(
        hass, "list_photos", {"frame": _device_id(hass)}, return_response=True
    )
    assert response["frame"] == _device_id(hass)
    assert [p["id"] for p in response["photos"]] == [
        str(PHOTO_ID),
        str(PHONE_ID),
        str(BIG_ID),
    ]
    assert response["photos"][1]["visible"] is False
    assert app.photos_calls[-1] == "frame1"


async def test_list_photos_only_returns_a_response(
    hass: HomeAssistant, app: FakeApp, entry: MockConfigEntry
) -> None:
    await _setup(hass, entry)
    with pytest.raises(ServiceValidationError):
        await _call(hass, "list_photos", {})


async def test_list_photos_missing_permission(
    hass: HomeAssistant, app: FakeApp, entry: MockConfigEntry
) -> None:
    await _setup(hass, entry)
    app.photos_errors = [error("missing_permission", 403)]
    with pytest.raises(ServiceValidationError, match="view"):
        await _call(hass, "list_photos", {}, return_response=True)


async def test_list_photos_needs_a_new_enough_app(
    hass: HomeAssistant, fake_app: FakeApp, entry: MockConfigEntry
) -> None:
    fake_app.status = status_body(version="0.2.1")
    await _setup(hass, entry)
    with pytest.raises(HomeAssistantError, match=r"0\.3\.0"):
        await _call(hass, "list_photos", {}, return_response=True)
    assert fake_app.photos_calls == []


async def test_list_photos_needs_a_frame_when_several_are_paired(
    hass: HomeAssistant, app: FakeApp, entry: MockConfigEntry
) -> None:
    app.status = status_body(["frame1", "hall"], version="0.3.0")
    await _setup(hass, entry)
    with pytest.raises(ServiceValidationError, match="Choose a frame"):
        await _call(hass, "list_photos", {}, return_response=True)


# hide and show


@pytest.mark.parametrize("service", ["hide", "show"])
async def test_hide_and_show(
    hass: HomeAssistant, app: FakeApp, entry: MockConfigEntry, service: str
) -> None:
    await _setup(hass, entry)
    response = await _call(
        hass,
        service,
        {"frame": _device_id(hass), "ids": [str(BIG_ID), PHONE_ID]},
        return_response=True,
    )
    assert response == {"requested": 2}
    bodies = app.hides if service == "hide" else app.shows
    assert bodies == [{"ids": [BIG_ID, PHONE_ID], "frame": "frame1"}]


@pytest.mark.parametrize("ids", [[], 0, True, 1.5, "abc", list(range(1, 102))])
async def test_hide_validates_ids(
    hass: HomeAssistant, app: FakeApp, entry: MockConfigEntry, ids: Any
) -> None:
    await _setup(hass, entry)
    with pytest.raises(vol.Invalid):
        await _call(hass, "hide", {"ids": ids})
    assert app.hides == []


async def test_hide_missing_permission(
    hass: HomeAssistant, app: FakeApp, entry: MockConfigEntry
) -> None:
    await _setup(hass, entry)
    app.visibility_errors = [error("missing_permission", 403)]
    with pytest.raises(ServiceValidationError, match="Allow deleting photos"):
        await _call(hass, "hide", {"ids": [PHOTO_ID]})


async def test_hide_needs_a_new_enough_app(
    hass: HomeAssistant, fake_app: FakeApp, entry: MockConfigEntry
) -> None:
    fake_app.status = status_body(version="0.2.1")
    await _setup(hass, entry)
    with pytest.raises(HomeAssistantError, match=r"0\.3\.0"):
        await _call(hass, "hide", {"ids": [PHOTO_ID]})
    assert fake_app.hides == []


# The photo count sensor


async def test_photo_count_sensor(
    hass: HomeAssistant, app: FakeApp, entry: MockConfigEntry
) -> None:
    await _setup(hass, entry)
    state = hass.states.get(COUNT)
    assert state is not None
    assert state.state == "3"
    assert state.attributes["visible"] == 2
    assert state.attributes["hidden"] == 1
    assert state.attributes["photo"] == 2
    assert state.attributes["video"] == 1


async def test_photo_count_unavailable_when_listing_fails(
    hass: HomeAssistant, app: FakeApp, entry: MockConfigEntry
) -> None:
    app.photos_errors = [error("missing_permission", 403)]
    await _setup(hass, entry)
    assert hass.states.get(COUNT).state == STATE_UNAVAILABLE


async def test_photo_count_refreshes_every_6_hours(
    hass: HomeAssistant,
    app: FakeApp,
    entry: MockConfigEntry,
    freezer: FrozenDateTimeFactory,
) -> None:
    await _setup(hass, entry)
    calls = len(app.photos_calls)
    app.photos = [photo(PHOTO_ID)]
    freezer.tick(timedelta(hours=5))
    async_fire_time_changed(hass)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert len(app.photos_calls) == calls
    freezer.tick(timedelta(hours=1, seconds=1))
    async_fire_time_changed(hass)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert hass.states.get(COUNT).state == "1"


async def test_photo_count_refreshes_after_a_send(
    hass: HomeAssistant,
    app: FakeApp,
    entry: MockConfigEntry,
    freezer: FrozenDateTimeFactory,
) -> None:
    await _setup(hass, entry)
    app.photos = [*app.photos, photo(PHOTO_ID + 1)]
    await _send(hass)
    freezer.tick(timedelta(seconds=15))  # past the refresh debounce
    async_fire_time_changed(hass)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert hass.states.get(COUNT).state == "4"


async def test_photo_count_is_read_after_a_replace_deletes_the_old_photo(
    hass: HomeAssistant,
    app: FakeApp,
    entry: MockConfigEntry,
    hass_storage: dict[str, Any],
) -> None:
    """The app runs one command at a time, so a listing asked for before the
    delete finishes would count the old photo too."""
    hass_storage[f"{DOMAIN}.{entry.entry_id}.slots"] = {
        "version": 1,
        "key": f"{DOMAIN}.{entry.entry_id}.slots",
        "data": {PEER_ID: {"picture": {"id": 5, "pending": [], "inflight": []}}},
    }
    await _setup(hass, entry)
    app.events.clear()
    app.delete_gate = asyncio.Event()
    task = hass.async_create_task(_send(hass, "picture"))
    for _ in range(100):
        await asyncio.sleep(0.01)
        if "delete" in app.events:
            break
    for _ in range(10):
        await asyncio.sleep(0.01)
    while_deleting = list(app.events)
    app.delete_gate.set()
    await task
    assert while_deleting == ["send", "delete"]
    await hass.async_block_till_done(wait_background_tasks=True)
    assert app.events == ["send", "delete", "photos"]


async def test_photo_count_can_be_updated_on_request(
    hass: HomeAssistant, app: FakeApp, entry: MockConfigEntry
) -> None:
    await _setup(hass, entry)
    await async_setup_component(hass, "homeassistant", {})
    app.photos = []
    await hass.services.async_call(
        "homeassistant", "update_entity", {"entity_id": COUNT}, blocking=True
    )
    await hass.async_block_till_done(wait_background_tasks=True)
    assert hass.states.get(COUNT).state == "0"


async def test_photo_count_does_not_poll_an_old_app(
    hass: HomeAssistant, fake_app: FakeApp, entry: MockConfigEntry
) -> None:
    fake_app.status = status_body(version="0.2.1")
    await _setup(hass, entry)
    assert fake_app.photos_calls == []
    assert hass.states.get(COUNT).state == STATE_UNAVAILABLE
    # Nor after a status poll, though the count holds no frames.
    await entry.runtime_data.status.async_refresh()
    await hass.async_block_till_done(wait_background_tasks=True)
    assert fake_app.photos_calls == []


async def test_photo_count_is_read_for_a_newly_paired_frame(
    hass: HomeAssistant, app: FakeApp, entry: MockConfigEntry
) -> None:
    """Not left unavailable until the next 6-hourly poll."""
    await _setup(hass, entry)
    app.status = status_body(["frame1", "hall"], version="0.3.0", may_manage=True)
    await entry.runtime_data.status.async_refresh()
    await hass.async_block_till_done(wait_background_tasks=True)
    assert hass.states.get("sensor.hall_photos").state == "3"


async def _next_info_poll(hass: HomeAssistant, freezer: FrozenDateTimeFactory) -> None:
    freezer.tick(timedelta(minutes=60, seconds=1))
    async_fire_time_changed(hass)
    await hass.async_block_till_done(wait_background_tasks=True)


async def test_photo_count_is_read_when_an_unreachable_frame_comes_back(
    hass: HomeAssistant,
    app: FakeApp,
    entry: MockConfigEntry,
    freezer: FrozenDateTimeFactory,
) -> None:
    """Not left unavailable until the next 6-hourly poll (seen live)."""
    app.info_errors = [error("unreachable", 504)]
    app.photos_errors = [error("unreachable", 504)]
    await _setup(hass, entry)
    assert hass.states.get(COUNT).state == STATE_UNAVAILABLE
    await _next_info_poll(hass, freezer)
    assert hass.states.get(COUNT).state == "3"


async def test_a_frame_that_hides_its_photos_is_listed_once_per_info_poll(
    hass: HomeAssistant,
    app: FakeApp,
    entry: MockConfigEntry,
    freezer: FrozenDateTimeFactory,
) -> None:
    """So permission given later shows within an info poll, at one listing
    per poll."""
    app.photos_errors = [error("missing_permission", 403) for _ in range(3)]
    await _setup(hass, entry)
    calls = len(app.photos_calls)
    await _next_info_poll(hass, freezer)
    await _next_info_poll(hass, freezer)
    assert len(app.photos_calls) == calls + 2


async def test_an_unreachable_frame_that_stays_off_is_not_listed_again(
    hass: HomeAssistant,
    app: FakeApp,
    entry: MockConfigEntry,
    freezer: FrozenDateTimeFactory,
) -> None:
    app.info_errors = [error("unreachable", 504) for _ in range(2)]
    app.photos_errors = [error("unreachable", 504)]
    await _setup(hass, entry)
    calls = len(app.photos_calls)
    await _next_info_poll(hass, freezer)
    assert len(app.photos_calls) == calls


async def test_photo_count_is_read_when_the_app_comes_back(
    hass: HomeAssistant, app: FakeApp, entry: MockConfigEntry
) -> None:
    """A listing that met the app restarting is not left until the next
    6-hourly poll: the next status poll that works asks again."""
    await _setup(hass, entry)
    data = entry.runtime_data
    with patch.object(data.api, "photos", side_effect=CannotConnect("restarting")):
        await data.photos.async_refresh()
    assert hass.states.get(COUNT).state == STATE_UNAVAILABLE
    app.photos = [photo(PHOTO_ID)]
    await data.status.async_refresh()
    await hass.async_block_till_done(wait_background_tasks=True)
    assert hass.states.get(COUNT).state == "1"


async def test_a_failed_info_poll_does_not_list_a_frame(
    hass: HomeAssistant, app: FakeApp, entry: MockConfigEntry
) -> None:
    """The info data kept from before says nothing about the frame now."""
    app.photos_errors = [error("missing_permission", 403)]
    await _setup(hass, entry)
    calls = len(app.photos_calls)
    data = entry.runtime_data
    with patch.object(data.api, "info", side_effect=CannotConnect("restarting")):
        await data.info.async_refresh()
    await hass.async_block_till_done(wait_background_tasks=True)
    assert len(app.photos_calls) == calls


async def test_device_lookups_are_not_deprecated(
    hass: HomeAssistant, app: FakeApp, entry: MockConfigEntry
) -> None:
    """async_get_device stops working in Home Assistant 2027.8.0."""
    await _setup(hass, entry)
    with patch.object(
        dr.DeviceRegistry,
        "async_get_device",
        side_effect=AssertionError("deprecated lookup"),
    ):
        sent = await _send(hass)
        listed = await _call(hass, "list_photos", {}, return_response=True)
    assert sent["frame"] == listed["frame"] == _device_id(hass)


async def test_a_send_to_a_frame_without_a_count_lists_it_after_the_delete(
    hass: HomeAssistant,
    app: FakeApp,
    entry: MockConfigEntry,
    hass_storage: dict[str, Any],
) -> None:
    """The send's own state update is not an info poll: the only listing is
    the one the send asks for after its slot delete."""
    hass_storage[f"{DOMAIN}.{entry.entry_id}.slots"] = {
        "version": 1,
        "key": f"{DOMAIN}.{entry.entry_id}.slots",
        "data": {PEER_ID: {"picture": {"id": 5, "pending": [], "inflight": []}}},
    }
    app.photos_errors = [error("missing_permission", 403)]
    await _setup(hass, entry)
    app.events.clear()
    app.delete_gate = asyncio.Event()
    task = hass.async_create_task(_send(hass, "picture"))
    for _ in range(100):
        await asyncio.sleep(0.01)
        if "delete" in app.events:
            break
    for _ in range(10):
        await asyncio.sleep(0.01)
    while_deleting = list(app.events)
    app.delete_gate.set()
    await task
    await hass.async_block_till_done(wait_background_tasks=True)
    assert while_deleting == ["send", "delete"]
    assert app.events == ["send", "delete", "photos"]


async def test_a_retry_lists_a_frame_without_a_count_once(
    hass: HomeAssistant, app: FakeApp, entry: MockConfigEntry
) -> None:
    """The retry's info poll does not also start a listing of its own."""
    app.photos_errors = [error("missing_permission", 403)]
    await _setup(hass, entry)
    data = entry.runtime_data
    down = CannotConnect("restarting")
    with (
        patch.object(data.api, "info", side_effect=down),
        patch.object(data.api, "photos", side_effect=down),
    ):
        await data.info.async_refresh()
        await data.photos.async_refresh()
    calls = len(app.photos_calls)
    await data.status.async_refresh()
    await hass.async_block_till_done(wait_background_tasks=True)
    assert len(app.photos_calls) == calls + 1


# Chosen ids for replace slots (the lost-answer case)


async def test_replace_sends_a_chosen_id_and_records_it_first(
    hass: HomeAssistant,
    app: FakeApp,
    entry: MockConfigEntry,
    hass_storage: dict[str, Any],
) -> None:
    await _setup(hass, entry)
    app.send_gate = asyncio.Event()
    task = hass.async_create_task(_send(hass, "picture"))
    for _ in range(100):
        await asyncio.sleep(0.01)
        if app.uploads:
            break
    (upload,) = app.uploads
    chosen = int(upload.fields["id"])
    assert 0 < chosen < 2**53
    # Stored before the upload began (not block_till_done: the send is gated).
    assert _slots(hass_storage, entry)["picture"]["inflight"] == [chosen]
    app.send_gate.set()
    response = await task
    assert response["id"] == chosen
    state = _slots(hass_storage, entry)["picture"]
    assert state["id"] == chosen
    assert state["inflight"] == []


async def test_each_replace_send_gets_a_new_id(
    hass: HomeAssistant, app: FakeApp, entry: MockConfigEntry
) -> None:
    await _setup(hass, entry)
    await _send(hass, "picture")
    await _send(hass, "picture")
    ids = [u.fields["id"] for u in app.uploads]
    assert len(set(ids)) == 2


async def test_a_failed_replace_send_queues_its_id_for_deletion(
    hass: HomeAssistant,
    app: FakeApp,
    entry: MockConfigEntry,
    hass_storage: dict[str, Any],
) -> None:
    """The frame may have stored the photo even though the answer was lost."""
    await _setup(hass, entry)
    app.send_errors = [error("timeout", 504)]
    with pytest.raises(HomeAssistantError):
        await _send(hass, "picture")
    lost = int(app.uploads[0].fields["id"])
    state = _slots(hass_storage, entry)["picture"]
    assert state["inflight"] == []
    assert state["pending"] == [lost]
    await _send(hass, "picture")
    assert lost in app.deleted_ids()


@pytest.mark.parametrize(
    "failure",
    [
        error("unreachable", 504),
        error("unpaired_on_frame", 409),
        error("not_paired", 409),
        error("too_large", 413),
        error("bad_request", 400),
    ],
    ids=["unreachable", "unpaired_on_frame", "not_paired", "too_large", "bad_request"],
)
async def test_a_send_that_cannot_have_stored_the_photo_queues_nothing(
    hass: HomeAssistant,
    app: FakeApp,
    entry: MockConfigEntry,
    hass_storage: dict[str, Any],
    failure: Any,
) -> None:
    """These fail before the photo reaches the frame, so there is nothing to
    delete later."""
    await _setup(hass, entry)
    app.send_errors = [failure]
    with pytest.raises(HomeAssistantError):
        await _send(hass, "picture")
    state = _slots(hass_storage, entry)["picture"]
    assert state["inflight"] == []
    assert state["pending"] == []


async def test_a_busy_app_queues_nothing(
    hass: HomeAssistant,
    app: FakeApp,
    entry: MockConfigEntry,
    hass_storage: dict[str, Any],
) -> None:
    await _setup(hass, entry)
    app.send_errors = [error("busy", 503, retry_after=0) for _ in range(2)]
    with pytest.raises(HomeAssistantError):
        await _send(hass, "picture")
    state = _slots(hass_storage, entry)["picture"]
    assert state["inflight"] == []
    assert state["pending"] == []


async def test_a_slot_stored_before_0_3_0_takes_a_chosen_id(
    hass: HomeAssistant,
    app: FakeApp,
    entry: MockConfigEntry,
    hass_storage: dict[str, Any],
) -> None:
    """A 0.2.x store has no "inflight" list."""
    hass_storage[f"{DOMAIN}.{entry.entry_id}.slots"] = {
        "version": 1,
        "key": f"{DOMAIN}.{entry.entry_id}.slots",
        "data": {PEER_ID: {"picture": {"id": 5, "pending": []}}},
    }
    await _setup(hass, entry)
    response = await _send(hass, "picture")
    assert response["replaced"] == 5
    chosen = int(app.uploads[0].fields["id"])
    state = _slots(hass_storage, entry)["picture"]
    assert state == {"id": chosen, "pending": [], "inflight": []}


async def test_a_cancelled_replace_send_queues_its_id_for_deletion(
    hass: HomeAssistant,
    app: FakeApp,
    entry: MockConfigEntry,
    hass_storage: dict[str, Any],
) -> None:
    """Cancelled mid-upload, the frame may still have stored the photo."""
    await _setup(hass, entry)
    app.send_gate = asyncio.Event()
    task = hass.async_create_task(_send(hass, "picture"))
    for _ in range(100):
        await asyncio.sleep(0.01)
        if app.uploads:
            break
    chosen = int(app.uploads[0].fields["id"])
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    app.send_gate.set()
    state = _slots(hass_storage, entry)["picture"]
    assert state["inflight"] == []
    assert state["pending"] == [chosen]


async def test_a_delete_during_a_slot_drain_does_not_fail_the_send(
    hass: HomeAssistant,
    app: FakeApp,
    entry: MockConfigEntry,
    hass_storage: dict[str, Any],
) -> None:
    """The delete action takes the old id out of the slot while the send's own
    delete of it is still waiting."""
    hass_storage[f"{DOMAIN}.{entry.entry_id}.slots"] = {
        "version": 1,
        "key": f"{DOMAIN}.{entry.entry_id}.slots",
        "data": {PEER_ID: {"picture": {"id": 5, "pending": [], "inflight": []}}},
    }
    await _setup(hass, entry)
    gate = asyncio.Event()
    app.delete_gate = gate
    send = hass.async_create_task(_send(hass, "picture"))
    for _ in range(100):
        await asyncio.sleep(0.01)
        if app.deletes:
            break
    app.delete_gate = None  # the delete action goes straight through
    await _call(hass, "delete", {"ids": [5]})
    # The send's delete, still waiting, then finds the photo already gone.
    app.delete_errors = [error("missing_photo", 404)]
    gate.set()
    response = await send
    assert response["replaced"] == 5
    state = _slots(hass_storage, entry)["picture"]
    assert state["pending"] == []


async def test_inflight_ids_left_by_a_restart_become_pending(
    hass: HomeAssistant,
    app: FakeApp,
    entry: MockConfigEntry,
    hass_storage: dict[str, Any],
) -> None:
    hass_storage[f"{DOMAIN}.{entry.entry_id}.slots"] = {
        "version": 1,
        "key": f"{DOMAIN}.{entry.entry_id}.slots",
        "data": {PEER_ID: {"picture": {"id": 5, "pending": [], "inflight": [77]}}},
    }
    await _setup(hass, entry)
    await _send(hass, "picture")
    assert 77 in app.deleted_ids()
    assert 5 in app.deleted_ids()


async def test_old_apps_get_no_chosen_id(
    hass: HomeAssistant, fake_app: FakeApp, entry: MockConfigEntry
) -> None:
    """An app before 0.3.0 would ignore it, so the slot keeps the old flow."""
    fake_app.status = status_body(version="0.2.1", may_manage=True)
    await _setup(hass, entry)
    await _send(hass, "picture")
    assert "id" not in fake_app.uploads[0].fields


async def test_a_send_without_replace_gets_no_chosen_id(
    hass: HomeAssistant, app: FakeApp, entry: MockConfigEntry
) -> None:
    await _setup(hass, entry)
    await _send(hass)
    assert "id" not in app.uploads[0].fields


# delete_sent and the history of what HA sent


async def test_sends_are_recorded(
    hass: HomeAssistant,
    app: FakeApp,
    entry: MockConfigEntry,
    hass_storage: dict[str, Any],
) -> None:
    await _setup(hass, entry)
    first = await _send(hass)
    second = await _send(hass, "picture")
    sent = _sent(hass_storage, entry)
    assert [s["id"] for s in sent] == [first["id"], second["id"]]
    assert [s["slot"] for s in sent] == [None, "picture"]
    assert all("sent" in s for s in sent)


async def test_history_keeps_the_last_500(
    hass: HomeAssistant,
    app: FakeApp,
    entry: MockConfigEntry,
    hass_storage: dict[str, Any],
) -> None:
    key = f"{DOMAIN}.{entry.entry_id}.sent"
    hass_storage[key] = {
        "version": 1,
        "key": key,
        "data": {
            PEER_ID: [
                {"id": i, "sent": "2026-12-01T00:00:00+00:00", "slot": None}
                for i in range(1, 501)
            ]
        },
    }
    await _setup(hass, entry)
    response = await _send(hass)
    sent = _sent(hass_storage, entry)
    assert len(sent) == 500
    assert sent[0]["id"] == 2
    assert sent[-1]["id"] == response["id"]


async def test_delete_sent(
    hass: HomeAssistant,
    app: FakeApp,
    entry: MockConfigEntry,
    hass_storage: dict[str, Any],
) -> None:
    await _setup(hass, entry)
    a = (await _send(hass))["id"]
    await _send(hass)
    # a is still on the frame; the second was deleted there by someone.
    app.photos = [photo(a), photo(PHONE_ID)]
    response = await _call(
        hass, "delete_sent", {"frame": _device_id(hass)}, return_response=True
    )
    assert response == {"deleted": 1, "already_gone": 1}
    assert app.deleted_ids() == [a]
    assert PHONE_ID not in app.deleted_ids()  # never HA's to delete
    assert _sent(hass_storage, entry) == []


async def test_delete_sent_older_than(
    hass: HomeAssistant,
    app: FakeApp,
    entry: MockConfigEntry,
    freezer: FrozenDateTimeFactory,
) -> None:
    await _setup(hass, entry)
    old = (await _send(hass))["id"]
    freezer.tick(timedelta(days=3))
    new = (await _send(hass))["id"]
    app.photos = [photo(old), photo(new)]
    response = await _call(
        hass, "delete_sent", {"older_than": {"days": 2}}, return_response=True
    )
    assert response == {"deleted": 1, "already_gone": 0}
    assert app.deleted_ids() == [old]


async def test_delete_sent_one_slot(
    hass: HomeAssistant,
    app: FakeApp,
    entry: MockConfigEntry,
    hass_storage: dict[str, Any],
) -> None:
    await _setup(hass, entry)
    plain = (await _send(hass))["id"]
    slotted = (await _send(hass, "picture"))["id"]
    app.photos = [photo(plain), photo(slotted)]
    response = await _call(
        hass, "delete_sent", {"slot": "picture"}, return_response=True
    )
    assert response == {"deleted": 1, "already_gone": 0}
    assert app.deleted_ids() == [slotted]
    # The slot no longer points at a deleted photo.
    assert _slots(hass_storage, entry)["picture"]["id"] is None
    assert [s["id"] for s in _sent(hass_storage, entry)] == [plain]


async def test_delete_sent_in_chunks_of_100(
    hass: HomeAssistant,
    app: FakeApp,
    entry: MockConfigEntry,
    hass_storage: dict[str, Any],
) -> None:
    key = f"{DOMAIN}.{entry.entry_id}.sent"
    ids = list(range(1, 251))
    hass_storage[key] = {
        "version": 1,
        "key": key,
        "data": {
            PEER_ID: [
                {"id": i, "sent": "2026-12-01T00:00:00+00:00", "slot": None}
                for i in ids
            ]
        },
    }
    app.photos = [photo(i) for i in ids]
    await _setup(hass, entry)
    response = await _call(hass, "delete_sent", {}, return_response=True)
    assert response == {"deleted": 250, "already_gone": 0}
    assert [len(d["ids"]) for d in app.deletes] == [100, 100, 50]


async def test_delete_sent_without_view_permission_is_refused(
    hass: HomeAssistant, app: FakeApp, entry: MockConfigEntry
) -> None:
    """Managing includes viewing, so a refused listing means no deleting."""
    await _setup(hass, entry)
    await _send(hass)
    await hass.async_block_till_done(wait_background_tasks=True)
    app.photos_errors = [error("missing_permission", 403)]
    with pytest.raises(ServiceValidationError):
        await _call(hass, "delete_sent", {})
    assert app.deletes == []


async def test_delete_sent_stops_on_another_list_error(
    hass: HomeAssistant, app: FakeApp, entry: MockConfigEntry
) -> None:
    await _setup(hass, entry)
    await _send(hass)
    await hass.async_block_till_done(wait_background_tasks=True)
    app.photos_errors = [error("unreachable", 504)]
    with pytest.raises(HomeAssistantError):
        await _call(hass, "delete_sent", {}, return_response=True)
    assert app.deletes == []


async def test_delete_sent_keeps_what_a_failed_delete_left(
    hass: HomeAssistant,
    app: FakeApp,
    entry: MockConfigEntry,
    hass_storage: dict[str, Any],
) -> None:
    await _setup(hass, entry)
    a = (await _send(hass))["id"]
    app.photos = [photo(a)]
    await hass.async_block_till_done(wait_background_tasks=True)
    app.delete_errors = [error("unreachable", 504)]
    with pytest.raises(HomeAssistantError):
        await _call(hass, "delete_sent", {}, return_response=True)
    assert [s["id"] for s in _sent(hass_storage, entry)] == [a]


async def test_the_delete_action_drops_ids_from_the_history(
    hass: HomeAssistant,
    app: FakeApp,
    entry: MockConfigEntry,
    hass_storage: dict[str, Any],
) -> None:
    await _setup(hass, entry)
    a = (await _send(hass))["id"]
    b = (await _send(hass))["id"]
    await _call(hass, "delete", {"ids": [a]})
    assert [s["id"] for s in _sent(hass_storage, entry)] == [b]


async def test_replace_drops_the_replaced_id_from_the_history(
    hass: HomeAssistant,
    app: FakeApp,
    entry: MockConfigEntry,
    hass_storage: dict[str, Any],
) -> None:
    await _setup(hass, entry)
    first = (await _send(hass, "picture"))["id"]
    second = (await _send(hass, "picture"))["id"]
    assert first in app.deleted_ids()
    assert [s["id"] for s in _sent(hass_storage, entry)] == [second]


@pytest.mark.parametrize(
    "data",
    [{"slot": "bad slot"}, {"older_than": "soon"}, {"slot": "x" * 65}],
)
async def test_delete_sent_validates(
    hass: HomeAssistant, app: FakeApp, entry: MockConfigEntry, data: dict
) -> None:
    await _setup(hass, entry)
    with pytest.raises(vol.Invalid):
        await _call(hass, "delete_sent", data, return_response=True)


# The orphaned-entry repair


def _issue(hass: HomeAssistant, entry: MockConfigEntry) -> ir.IssueEntry | None:
    return ir.async_get(hass).async_get_issue(DOMAIN, f"orphaned_{entry.entry_id}")


async def _refresh_status(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    await entry.runtime_data.status.async_refresh()
    await hass.async_block_till_done()


async def test_a_reinstalled_app_raises_a_fixable_issue(
    hass: HomeAssistant, app: FakeApp, entry: MockConfigEntry
) -> None:
    await _setup(hass, entry)
    assert _issue(hass, entry) is None
    app.instance_id = "a-new-install"
    with patch("conftest.TOKEN", "the-new-token"):
        await _refresh_status(hass, entry)
    issue = _issue(hass, entry)
    assert issue is not None
    assert issue.is_fixable
    assert issue.translation_key == "app_reinstalled"


async def test_a_rejected_token_on_the_same_install_raises_the_other_issue(
    hass: HomeAssistant, app: FakeApp, entry: MockConfigEntry
) -> None:
    await _setup(hass, entry)
    with patch("conftest.TOKEN", "the-new-token"):
        await _refresh_status(hass, entry)
    issue = _issue(hass, entry)
    assert issue is not None
    assert issue.translation_key == "token_rejected"


async def test_an_old_app_without_the_instance_endpoint_raises_token_rejected(
    hass: HomeAssistant, app: FakeApp, entry: MockConfigEntry
) -> None:
    await _setup(hass, entry)
    app.instance_id = None
    with patch("conftest.TOKEN", "the-new-token"):
        await _refresh_status(hass, entry)
    assert _issue(hass, entry).translation_key == "token_rejected"


async def test_an_unreachable_app_raises_no_issue(
    hass: HomeAssistant, app: FakeApp, entry: MockConfigEntry
) -> None:
    await _setup(hass, entry)
    await app.server.close()
    await _refresh_status(hass, entry)
    assert _issue(hass, entry) is None


async def test_the_issue_clears_when_the_token_works_again(
    hass: HomeAssistant, app: FakeApp, entry: MockConfigEntry
) -> None:
    await _setup(hass, entry)
    with patch("conftest.TOKEN", "the-new-token"):
        await _refresh_status(hass, entry)
    assert _issue(hass, entry) is not None
    await _refresh_status(hass, entry)
    assert _issue(hass, entry) is None


async def test_the_fix_removes_the_entry(
    hass: HomeAssistant, app: FakeApp, entry: MockConfigEntry, hass_client
) -> None:
    await _setup(hass, entry)
    assert await async_setup_component(hass, "repairs", {})
    app.instance_id = "a-new-install"
    with patch("conftest.TOKEN", "the-new-token"):
        await _refresh_status(hass, entry)
    client = await hass_client()
    resp = await client.post(
        "/api/repairs/issues/fix",
        json={"handler": DOMAIN, "issue_id": f"orphaned_{entry.entry_id}"},
    )
    assert resp.status == 200
    flow = await resp.json()
    assert flow["step_id"] == "confirm"
    resp = await client.post(f"/api/repairs/issues/fix/{flow['flow_id']}", json={})
    assert resp.status == 200
    assert (await resp.json())["type"] == "create_entry"
    await hass.async_block_till_done()
    assert hass.config_entries.async_get_entry(entry.entry_id) is None
    assert _issue(hass, entry) is None


async def test_removing_the_entry_clears_its_issue_and_stores(
    hass: HomeAssistant,
    app: FakeApp,
    entry: MockConfigEntry,
    hass_storage: dict[str, Any],
) -> None:
    """Removed by hand rather than through the fix, nothing is left behind."""
    await _setup(hass, entry)
    await _send(hass, "picture")
    await hass.async_block_till_done(wait_background_tasks=True)
    assert f"{DOMAIN}.{entry.entry_id}.slots" in hass_storage
    assert f"{DOMAIN}.{entry.entry_id}.sent" in hass_storage
    with patch("conftest.TOKEN", "the-new-token"):
        await _refresh_status(hass, entry)
    assert _issue(hass, entry) is not None
    registry = ir.async_get(hass)
    ir.async_create_issue(
        hass,
        DOMAIN,
        f"missing_permission_{PEER_ID}",
        is_fixable=False,
        severity=ir.IssueSeverity.WARNING,
        translation_key="missing_permission",
    )
    assert await hass.config_entries.async_remove(entry.entry_id)
    await hass.async_block_till_done()
    assert _issue(hass, entry) is None
    assert registry.async_get_issue(DOMAIN, f"missing_permission_{PEER_ID}") is None
    assert f"{DOMAIN}.{entry.entry_id}.slots" not in hass_storage
    assert f"{DOMAIN}.{entry.entry_id}.sent" not in hass_storage


# Docs


def test_new_services_are_described() -> None:
    services = yaml.safe_load((COMPONENT / "services.yaml").read_text())
    strings = json.loads((COMPONENT / "strings.json").read_text())
    for name in ("list_photos", "hide", "show", "delete_sent"):
        assert name in services
        assert strings["services"][name]["name"]
        for field in services[name].get("fields", {}):
            assert strings["services"][name]["fields"][field]["name"]
    for key in ("app_reinstalled", "token_rejected"):
        issue = strings["issues"][key]
        assert issue["title"]
        assert issue["fix_flow"]["step"]["confirm"]["description"]
        # hassfest: a fixable issue takes its text from the fix flow only.
        assert "description" not in issue
    assert strings["entity"]["sensor"]["photos"]["name"]


def test_translations_match_strings() -> None:
    assert (COMPONENT / "strings.json").read_text() == (
        COMPONENT / "translations" / "en.json"
    ).read_text()


# Changes made on the app's own page (PLAN.md 21)

CHANGED_AT = "2026-12-23T15:50:00.000000+00:00"


async def _status_poll(
    hass: HomeAssistant,
    app: FakeApp,
    entry: MockConfigEntry,
    freezer: FrozenDateTimeFactory,
    photos_changed: Any,
) -> None:
    """One status poll, past the photo count's 10 s debounce."""
    app.status = {**app.status, "photos_changed": photos_changed}
    if photos_changed is ...:
        del app.status["photos_changed"]
    freezer.tick(timedelta(seconds=11))
    await entry.runtime_data.status.async_refresh()
    await hass.async_block_till_done(wait_background_tasks=True)


async def test_a_change_on_the_page_lists_the_photos_again(
    hass: HomeAssistant,
    app: FakeApp,
    entry: MockConfigEntry,
    freezer: FrozenDateTimeFactory,
) -> None:
    await _setup(hass, entry)
    await _status_poll(hass, app, entry, freezer, None)
    assert hass.states.get(COUNT).state == "3"
    app.photos = [photo(PHOTO_ID)]
    await _status_poll(hass, app, entry, freezer, CHANGED_AT)
    assert hass.states.get(COUNT).state == "1"


async def test_the_same_page_change_does_not_list_again(
    hass: HomeAssistant,
    app: FakeApp,
    entry: MockConfigEntry,
    freezer: FrozenDateTimeFactory,
) -> None:
    await _setup(hass, entry)
    await _status_poll(hass, app, entry, freezer, None)
    await _status_poll(hass, app, entry, freezer, CHANGED_AT)
    calls = len(app.photos_calls)
    await _status_poll(hass, app, entry, freezer, CHANGED_AT)
    assert len(app.photos_calls) == calls
    await _status_poll(hass, app, entry, freezer, "2026-12-23T15:51:00.000000+00:00")
    assert len(app.photos_calls) == calls + 1


async def test_the_first_page_change_seen_is_only_recorded(
    hass: HomeAssistant,
    app: FakeApp,
    entry: MockConfigEntry,
    freezer: FrozenDateTimeFactory,
) -> None:
    """Setup lists the photos anyway, so a change made before it is not news."""
    app.status = {**app.status, "photos_changed": CHANGED_AT}
    await _setup(hass, entry)
    calls = len(app.photos_calls)
    await _status_poll(hass, app, entry, freezer, CHANGED_AT)
    assert len(app.photos_calls) == calls


@pytest.mark.parametrize("value", [None, ...], ids=["null", "absent"])
async def test_no_page_change_does_not_list(
    hass: HomeAssistant,
    app: FakeApp,
    entry: MockConfigEntry,
    freezer: FrozenDateTimeFactory,
    value: Any,
) -> None:
    """Null (nothing changed since the app started) and an older app without
    the field never count as a change, even after a value was seen."""
    await _setup(hass, entry)
    await _status_poll(hass, app, entry, freezer, CHANGED_AT)
    calls = len(app.photos_calls)
    await _status_poll(hass, app, entry, freezer, value)
    await _status_poll(hass, app, entry, freezer, value)
    assert len(app.photos_calls) == calls


async def test_a_page_change_after_the_app_restarts_lists_again(
    hass: HomeAssistant,
    app: FakeApp,
    entry: MockConfigEntry,
    freezer: FrozenDateTimeFactory,
) -> None:
    await _setup(hass, entry)
    await _status_poll(hass, app, entry, freezer, None)
    await _status_poll(hass, app, entry, freezer, CHANGED_AT)
    await _status_poll(hass, app, entry, freezer, None)  # app restarted
    app.photos = [photo(PHOTO_ID)]
    await _status_poll(hass, app, entry, freezer, "2026-12-23T16:10:00.000000+00:00")
    assert hass.states.get(COUNT).state == "1"


async def test_frame_lookups_do_not_read_config_entries(
    hass: HomeAssistant, app: FakeApp, entry: MockConfigEntry
) -> None:
    """DeviceEntry.config_entries is deprecated in Home Assistant 2026.12 and
    stops working in 2027.10.0 (PLAN.md 22)."""
    await _setup(hass, entry)
    device_id = _device_id(hass)

    def deprecated(_self: Any) -> set[str]:
        raise AssertionError("DeviceEntry.config_entries is deprecated")

    with patch.object(dr.DeviceEntry, "config_entries", property(deprecated)):
        sent = await _send_to(hass, device_id)
        listed = await _call(
            hass, "list_photos", {"frame": device_id}, return_response=True
        )
    assert sent["frame"] == listed["frame"] == device_id


async def _send_to(hass: HomeAssistant, device_id: str) -> dict:
    with patch(
        "custom_components.unframeo.services.camera.async_get_image",
        return_value=Image(content_type="image/jpeg", content=JPEG),
    ):
        return await _call(
            hass,
            "send",
            {"camera_entity_id": "camera.garden", "frame": device_id},
            return_response=True,
        )
