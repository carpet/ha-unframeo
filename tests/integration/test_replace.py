"""Tests for the replace option on unframeo.send (PLAN.md 16.5). Written
before the code. Slot names and pictures are generic on purpose."""

from __future__ import annotations

import asyncio
import copy
import logging
from pathlib import Path
from typing import Any
from unittest.mock import patch

from conftest import PHOTO_ID, FakeApp, error, status_body
from homeassistant.components.camera import Image
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr, issue_registry as ir
from homeassistant.helpers.storage import Store
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry
import voluptuous as vol
import yaml

from custom_components.unframeo.const import DOMAIN

JPEG = b"\xff\xd8\xff\xe0" + b"\x00\x10JFIF" + b"\x01" * 32
COMPONENT = Path(__file__).parents[2] / "custom_components" / "unframeo"
P0, P1, P2 = PHOTO_ID, PHOTO_ID + 1, PHOTO_ID + 2


async def _send(
    hass: HomeAssistant, replace: str | None, frame: str | None = None
) -> dict:
    data: dict = {"camera_entity_id": "camera.garden"}
    if replace is not None:
        data["replace"] = replace
    if frame is not None:
        data["frame"] = frame
    with patch(
        "custom_components.unframeo.services.camera.async_get_image",
        return_value=Image(content_type="image/jpeg", content=JPEG),
    ):
        return await hass.services.async_call(
            DOMAIN, "send", data, blocking=True, return_response=True
        )


async def _setup(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)


def _device_id(hass: HomeAssistant, peer_id: str) -> str:
    registry = dr.async_get(hass)
    devices = [
        d
        for e in hass.config_entries.async_entries(DOMAIN)
        for d in dr.async_entries_for_config_entry(registry, e.entry_id)
        if (DOMAIN, peer_id) in d.identifiers
    ]
    assert len(devices) == 1
    return devices[0].id


def _issues(hass: HomeAssistant) -> list[ir.IssueEntry]:
    return [i for i in ir.async_get(hass).issues.values() if i.domain == DOMAIN]


@pytest.fixture
def app(fake_app: FakeApp) -> FakeApp:
    fake_app.status = status_body(version="0.2.0", may_manage=True)
    return fake_app


# The basics


async def test_first_send_deletes_nothing(
    hass: HomeAssistant, app: FakeApp, entry: MockConfigEntry
) -> None:
    await _setup(hass, entry)
    response = await _send(hass, "picture")
    assert response["id"] == P0
    assert response["replaced"] is None
    assert app.deletes == []


async def test_second_send_deletes_the_first(
    hass: HomeAssistant, app: FakeApp, entry: MockConfigEntry
) -> None:
    await _setup(hass, entry)
    await _send(hass, "picture")
    response = await _send(hass, "picture")
    assert response["id"] == P1
    assert response["replaced"] == P0
    assert app.deletes == [{"ids": [P0], "frame": "frame1"}]


async def test_without_replace_nothing_is_deleted(
    hass: HomeAssistant, app: FakeApp, entry: MockConfigEntry
) -> None:
    await _setup(hass, entry)
    await _send(hass, None)
    response = await _send(hass, None)
    assert "replaced" not in response
    assert app.deletes == []


async def test_slots_are_independent(
    hass: HomeAssistant, app: FakeApp, entry: MockConfigEntry
) -> None:
    await _setup(hass, entry)
    await _send(hass, "one")
    await _send(hass, "two")
    assert app.deletes == []


async def test_slots_are_per_frame(
    hass: HomeAssistant, fake_app: FakeApp, entry: MockConfigEntry
) -> None:
    fake_app.status = status_body(["frame1", "hall"], version="0.2.0")
    await _setup(hass, entry)
    await _send(hass, "picture", _device_id(hass, "0123456789abcdef"))
    await _send(hass, "picture", _device_id(hass, "hall-peer"))
    assert fake_app.deletes == []


async def test_a_failed_send_deletes_nothing(
    hass: HomeAssistant, app: FakeApp, entry: MockConfigEntry
) -> None:
    await _setup(hass, entry)
    await _send(hass, "picture")
    app.send_errors = [error("unreachable", 504)]
    with pytest.raises(HomeAssistantError):
        await _send(hass, "picture")
    assert app.deletes == []
    # The slot still holds the first photo.
    await _send(hass, "picture")
    assert app.deleted_ids() == [P0]


@pytest.mark.parametrize("slot", ["", "a" * 65, "two words", "slash/slot", "picture\n"])
async def test_replace_is_validated(
    hass: HomeAssistant, app: FakeApp, entry: MockConfigEntry, slot: str
) -> None:
    await _setup(hass, entry)
    await _send(hass, "a-valid_slot.1")  # accepted, so the refusal below is real
    with pytest.raises(vol.Invalid):
        await _send(hass, slot)
    assert len(app.uploads) == 1


# Failures and the retry list


async def test_failed_delete_is_queued_and_retried(
    hass: HomeAssistant, app: FakeApp, entry: MockConfigEntry
) -> None:
    await _setup(hass, entry)
    await _send(hass, "picture")
    app.delete_errors = [error("unreachable", 504)]
    response = await _send(hass, "picture")  # the send itself succeeds
    assert response["id"] == P1
    assert response["replaced"] is None
    await _send(hass, "picture")
    # One id per call: the queued P0 again, then P1.
    assert [body["ids"] for body in app.deletes] == [[P0], [P0], [P1]]


async def test_queued_id_survives_a_restart(
    hass: HomeAssistant, app: FakeApp, entry: MockConfigEntry
) -> None:
    await _setup(hass, entry)
    await _send(hass, "picture")
    app.delete_errors = [error("timeout", 504)]
    await _send(hass, "picture")
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    await _send(hass, "picture")
    assert app.deleted_ids() == [P0, P0, P1]


async def test_slot_survives_a_restart(
    hass: HomeAssistant, app: FakeApp, entry: MockConfigEntry
) -> None:
    await _setup(hass, entry)
    await _send(hass, "picture")
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    await _send(hass, "picture")
    assert app.deleted_ids() == [P0]


async def test_retry_list_is_capped(
    hass: HomeAssistant,
    app: FakeApp,
    entry: MockConfigEntry,
    caplog: pytest.LogCaptureFixture,
) -> None:
    await _setup(hass, entry)
    await _send(hass, "picture")
    # 22 more sends whose deletes all fail: 22 ids queued, capped at 20.
    for _ in range(22):
        app.delete_errors = [error("unreachable", 504)] * 30
        with caplog.at_level(logging.WARNING):
            await _send(hass, "picture")
    app.delete_errors = []
    app.deletes.clear()
    await _send(hass, "picture")
    assert all(len(body["ids"]) == 1 for body in app.deletes)
    deleted = app.deleted_ids()
    # The two oldest were dropped with a warning, the rest go now.
    assert P0 not in deleted
    assert P1 not in deleted
    assert P2 in deleted
    assert "picture" in caplog.text


async def test_missing_permission_queues_nothing_and_raises_a_repair(
    hass: HomeAssistant, app: FakeApp, entry: MockConfigEntry
) -> None:
    await _setup(hass, entry)
    await _send(hass, "picture")
    app.delete_errors = [error("missing_permission", 403)]
    await _send(hass, "picture")
    assert len(_issues(hass)) == 1
    app.deletes.clear()
    await _send(hass, "picture")
    # P0 was not queued; only P1 goes, and the repair clears.
    assert app.deleted_ids() == [P1]
    assert _issues(hass) == []


async def test_old_app_deletes_nothing_and_raises_a_repair(
    hass: HomeAssistant, fake_app: FakeApp, entry: MockConfigEntry
) -> None:
    fake_app.status = status_body(version="0.1.1")
    await _setup(hass, entry)
    await _send(hass, "picture")
    response = await _send(hass, "picture")  # still sent
    assert response["id"] == P1
    assert fake_app.deletes == []
    assert len(_issues(hass)) == 1


async def test_old_app_never_queues_the_old_id(
    hass: HomeAssistant, fake_app: FakeApp, entry: MockConfigEntry
) -> None:
    """Review 2026-12-13: the version is checked before the pending list is
    touched, so a concurrent drain cannot take the id from under it."""
    fake_app.status = status_body(version="0.1.1")
    await _setup(hass, entry)
    await _send(hass, "picture")
    saved: list[dict] = []

    async def record(self: Store, data: dict) -> None:
        saved.append(copy.deepcopy(data))

    with patch.object(Store, "async_save", autospec=True, side_effect=record):
        await _send(hass, "picture")
    slots = [s for d in saved if "picture" in str(d) for s in _all_slots(d)]
    assert slots
    assert all(s["pending"] == [] for s in slots)


def _all_slots(data: dict) -> list[dict]:
    return [
        slot
        for frames in data.values()
        if isinstance(frames, dict)
        for slot in frames.values()
        if isinstance(slot, dict) and "pending" in slot
    ]


async def test_missing_old_photo_counts_as_replaced(
    hass: HomeAssistant, app: FakeApp, entry: MockConfigEntry
) -> None:
    """D3: someone deleted it on the frame already."""
    await _setup(hass, entry)
    await _send(hass, "picture")
    app.delete_errors = [error("missing_photo", 404)]
    response = await _send(hass, "picture")
    assert response["replaced"] == P0
    app.deletes.clear()
    await _send(hass, "picture")
    assert app.deleted_ids() == [P1]


async def test_frame_missing_from_cached_status_is_still_recorded(
    hass: HomeAssistant, app: FakeApp, entry: MockConfigEntry
) -> None:
    """Review 2026-12-13: a frame paired since the last status refresh is
    looked up again, not dropped from its slot."""
    await _setup(hass, entry)
    app.status = status_body(["hall"], version="0.2.0", may_manage=True)
    app.send_frame = "hall"
    await _send(hass, "picture")
    await _send(hass, "picture")
    assert app.deletes == [{"ids": [P0], "frame": "hall"}]


# Concurrency (H1)


async def test_two_sends_at_once_strand_nothing(
    hass: HomeAssistant, app: FakeApp, entry: MockConfigEntry
) -> None:
    await _setup(hass, entry)
    await _send(hass, "picture")
    app.send_gate = asyncio.Event()
    first = asyncio.create_task(_send(hass, "picture"))
    second = asyncio.create_task(_send(hass, "picture"))
    while len(app.uploads) < 3:
        await asyncio.sleep(0.01)
    app.send_gate.set()
    await asyncio.gather(first, second)
    # P0 and P1 each deleted exactly once; P2 is what the slot holds.
    assert sorted(app.deleted_ids()) == [P0, P1]
    app.deletes.clear()
    app.send_gate = None
    await _send(hass, "picture")
    assert app.deleted_ids() == [P2]


# Other slots and forgotten frames (L11)


async def test_a_send_retries_at_most_three_ids_of_other_slots(
    hass: HomeAssistant, app: FakeApp, entry: MockConfigEntry
) -> None:
    await _setup(hass, entry)
    await _send(hass, "abandoned")
    for _ in range(5):
        app.delete_errors = [error("unreachable", 504)] * 30
        await _send(hass, "abandoned")
    app.delete_errors = []
    app.deletes.clear()
    await _send(hass, "other")
    assert len(app.deletes) == 3
    assert all(len(body["ids"]) == 1 for body in app.deletes)


async def test_a_send_without_replace_retries_at_most_three_ids_of_other_slots(
    hass: HomeAssistant, app: FakeApp, entry: MockConfigEntry
) -> None:
    await _setup(hass, entry)
    await _send(hass, "abandoned")
    for _ in range(5):
        app.delete_errors = [error("unreachable", 504)] * 30
        await _send(hass, "abandoned")
    app.delete_errors = []
    app.deletes.clear()
    response = await _send(hass, None)
    assert "replaced" not in response
    assert len(app.deletes) == 3
    assert all(len(body["ids"]) == 1 for body in app.deletes)


async def test_a_send_without_replace_deletes_nothing_on_an_old_app(
    hass: HomeAssistant, app: FakeApp, entry: MockConfigEntry
) -> None:
    await _setup(hass, entry)
    await _send(hass, "abandoned")
    app.delete_errors = [error("unreachable", 504)]
    await _send(hass, "abandoned")  # leaves P0 queued
    app.status = status_body(version="0.1.1")
    await entry.runtime_data.status.async_refresh()
    app.delete_errors = []
    app.deletes.clear()
    await _send(hass, None)
    assert app.deletes == []


async def test_forgetting_a_frame_drops_its_slots(
    hass: HomeAssistant,
    fake_app: FakeApp,
    entry: MockConfigEntry,
    caplog: pytest.LogCaptureFixture,
    hass_storage: dict[str, Any],
) -> None:
    fake_app.status = status_body(["frame1", "hall"], version="0.2.0")
    await _setup(hass, entry)
    hall = _device_id(hass, "hall-peer")
    await _send(hass, "picture", hall)
    fake_app.delete_errors = [error("unreachable", 504)]
    await _send(hass, "picture", hall)
    key = f"{DOMAIN}.{entry.entry_id}.slots"
    assert "hall-peer" in hass_storage[key]["data"]
    fake_app.status = status_body(["frame1"], version="0.2.0")
    with caplog.at_level(logging.WARNING):
        await entry.runtime_data.status.async_refresh()
        await hass.async_block_till_done()
    assert "undeleted" in caplog.text
    assert "hall-peer" not in hass_storage[key]["data"]


# Description


def test_replace_is_described() -> None:
    services = yaml.safe_load((COMPONENT / "services.yaml").read_text())
    assert "replace" in services["send"]["fields"]
    strings = (COMPONENT / "strings.json").read_text()
    assert '"replace"' in strings
