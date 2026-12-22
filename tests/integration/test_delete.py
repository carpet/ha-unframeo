"""Tests for the unframeo.delete action and what supports it (PLAN.md 15.5,
15.6). Written before the code."""

from __future__ import annotations

from datetime import timedelta
import logging
from pathlib import Path
from unittest.mock import patch

from conftest import PEER_ID, PHOTO_ID, FakeApp, error, status_body
from freezegun.api import FrozenDateTimeFactory
from homeassistant.components.camera import Image
from homeassistant.const import (
    STATE_OFF,
    STATE_ON,
    STATE_UNAVAILABLE,
    STATE_UNKNOWN,
    EntityCategory,
)
from homeassistant.core import HomeAssistant, State
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import (
    device_registry as dr,
    entity_registry as er,
    restore_state,
)
from homeassistant.setup import async_setup_component
import pytest
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_fire_time_changed,
    mock_restore_cache,
    mock_restore_cache_with_extra_data,
)
import voluptuous as vol
import yaml

from custom_components.unframeo import api
from custom_components.unframeo.const import DOMAIN

MAX_ID = 2**63 - 1
MIN_ID = -(2**63)  # phone-app photos have negative ids (step 0)
MAY_MANAGE = "binary_sensor.frame1_may_manage_photos"
LAST_SENT = "sensor.frame1_last_sent"
COMPONENT = Path(__file__).parents[2] / "custom_components" / "unframeo"
JPEG = b"\xff\xd8\xff\xe0" + b"\x00\x10JFIF" + b"\x01" * 32


@pytest.fixture
def app_0_2(fake_app: FakeApp) -> FakeApp:
    """An app new enough to delete."""
    fake_app.status = status_body(version="0.2.0", may_manage=True)
    return fake_app


async def _delete(hass: HomeAssistant, data: dict, **kwargs):
    # Without this, "action not found" would pass the tests that expect an
    # error.
    assert hass.services.has_service(DOMAIN, "delete")
    return await hass.services.async_call(
        DOMAIN, "delete", data, blocking=True, **kwargs
    )


def _device_id(hass: HomeAssistant, peer_id: str = PEER_ID) -> str:
    registry = dr.async_get(hass)
    devices = [
        d
        for e in hass.config_entries.async_entries(DOMAIN)
        for d in dr.async_entries_for_config_entry(registry, e.entry_id)
        if (DOMAIN, peer_id) in d.identifiers
    ]
    assert len(devices) == 1
    return devices[0].id


# Schema


@pytest.mark.parametrize(
    ("ids", "sent"),
    [
        (PHOTO_ID, [PHOTO_ID]),
        ([PHOTO_ID, 2], [PHOTO_ID, 2]),
        (str(PHOTO_ID), [PHOTO_ID]),
        ([str(PHOTO_ID), 3], [PHOTO_ID, 3]),
        ([MAX_ID], [MAX_ID]),
        ([-5, MIN_ID], [-5, MIN_ID]),
        ("-5", [-5]),
        (list(range(1, 101)), list(range(1, 101))),
    ],
    ids=[
        "single",
        "list",
        "digit-string",
        "mixed",
        "max",
        "negative",
        "negative-string",
        "100",
    ],
)
async def test_delete_ids(
    hass: HomeAssistant, app_0_2: FakeApp, entry: MockConfigEntry, ids, sent
) -> None:
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    response = await _delete(hass, {"ids": ids}, return_response=True)
    assert response == {"requested": len(sent)}
    (body,) = app_0_2.deletes
    assert body["ids"] == sent


@pytest.mark.parametrize(
    "ids",
    [
        [],
        0,
        MIN_ID - 1,
        MAX_ID + 1,
        True,
        [True],
        1.0,
        [1.5],
        "12a",
        [None],
        list(range(1, 102)),
    ],
    ids=[
        "empty",
        "zero",
        "under-int64",
        "over-int64",
        "bool",
        "bool-in-list",
        "float",
        "float-in-list",
        "not-digits",
        "null",
        "over-100",
    ],
)
async def test_delete_ids_refused(
    hass: HomeAssistant, app_0_2: FakeApp, entry: MockConfigEntry, ids
) -> None:
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    with pytest.raises((vol.Invalid, ServiceValidationError)):
        await _delete(hass, {"ids": ids})
    assert app_0_2.deletes == []


# Which frame


async def test_delete_targets_a_device(
    hass: HomeAssistant, fake_app: FakeApp, entry: MockConfigEntry
) -> None:
    fake_app.status = status_body(["frame1", "hall"], version="0.2.0")
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    await _delete(hass, {"ids": [1], "frame": _device_id(hass, "hall-peer")})
    assert fake_app.deletes[0]["frame"] == "hall"


async def test_delete_needs_a_frame_when_several_are_paired(
    hass: HomeAssistant, fake_app: FakeApp, entry: MockConfigEntry
) -> None:
    fake_app.status = status_body(["frame1", "hall"], version="0.2.0")
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    with pytest.raises(ServiceValidationError):
        await _delete(hass, {"ids": [1]})
    assert fake_app.deletes == []


# App version


@pytest.mark.parametrize("version", ["0.1.1", "0.1.0"])
async def test_delete_on_an_old_app(
    hass: HomeAssistant, fake_app: FakeApp, entry: MockConfigEntry, version: str
) -> None:
    fake_app.status = status_body(version=version)
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    with pytest.raises(HomeAssistantError, match=r"Update the unframeo app to 0\.2\.0"):
        await _delete(hass, {"ids": [1]})
    assert fake_app.deletes == []


async def test_delete_with_an_unparseable_version_is_tried(
    hass: HomeAssistant, fake_app: FakeApp, entry: MockConfigEntry
) -> None:
    fake_app.status = status_body(version="dev")
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    await _delete(hass, {"ids": [1]})
    assert len(fake_app.deletes) == 1


# Errors and retries


async def test_delete_retries_once_when_busy(
    hass: HomeAssistant, app_0_2: FakeApp, entry: MockConfigEntry
) -> None:
    app_0_2.delete_errors = [error("busy", 503, retry_after=0)]
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    await _delete(hass, {"ids": [1]})
    assert len(app_0_2.deletes) == 2


async def test_delete_busy_twice_fails(
    hass: HomeAssistant, app_0_2: FakeApp, entry: MockConfigEntry
) -> None:
    app_0_2.delete_errors = [
        error("busy", 503, retry_after=0),
        error("busy", 503, retry_after=0),
    ]
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    with pytest.raises(HomeAssistantError):
        await _delete(hass, {"ids": [1]})
    assert len(app_0_2.deletes) == 2


async def test_delete_never_retries_a_timeout(
    hass: HomeAssistant, app_0_2: FakeApp, entry: MockConfigEntry
) -> None:
    app_0_2.delete_errors = [error("timeout", 504)]
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    with pytest.raises(HomeAssistantError):
        await _delete(hass, {"ids": [1]})
    assert len(app_0_2.deletes) == 1


async def test_delete_missing_permission(
    hass: HomeAssistant, app_0_2: FakeApp, entry: MockConfigEntry
) -> None:
    app_0_2.delete_errors = [error("missing_permission", 403)]
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    with pytest.raises(ServiceValidationError, match="Allow deleting photos"):
        await _delete(hass, {"ids": [1]})


@pytest.mark.parametrize(
    ("code", "status"), [("declined", 403), ("unreachable", 504), ("failed", 502)]
)
async def test_delete_other_errors(
    hass: HomeAssistant,
    app_0_2: FakeApp,
    entry: MockConfigEntry,
    code: str,
    status: int,
) -> None:
    app_0_2.delete_errors = [error(code, status)]
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    with pytest.raises(HomeAssistantError):
        await _delete(hass, {"ids": [1]})


async def test_delete_missing_single_id_counts_as_deleted(
    hass: HomeAssistant,
    app_0_2: FakeApp,
    entry: MockConfigEntry,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """D3 for a single id. Whether the app ever reports missing_photo depends
    on step 0; the batch rule is decided after it."""
    app_0_2.delete_errors = [error("missing_photo", 404)]
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    with caplog.at_level(logging.WARNING):
        response = await _delete(hass, {"ids": [7]}, return_response=True)
    assert response == {"requested": 1, "missing": [7]}
    assert "7" in caplog.text


def test_delete_timeout_covers_the_app() -> None:
    # 120 lock + 180 command + 30 kill margin + 20 slack.
    assert api.DELETE_TIMEOUT == 350


# May manage photos


@pytest.mark.parametrize(
    ("may_manage", "state"),
    [(True, STATE_ON), (False, STATE_OFF), (None, STATE_UNKNOWN)],
)
async def test_may_manage_sensor(
    hass: HomeAssistant,
    fake_app: FakeApp,
    entry: MockConfigEntry,
    may_manage: bool | None,
    state: str,
) -> None:
    fake_app.status = status_body(version="0.2.0", may_manage=may_manage)
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert hass.states.get(MAY_MANAGE).state == state
    reg = er.async_get(hass).async_get(MAY_MANAGE)
    assert reg.entity_category == EntityCategory.DIAGNOSTIC


async def _setup(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)


async def test_may_manage_keeps_its_last_answer(
    hass: HomeAssistant, fake_app: FakeApp, entry: MockConfigEntry
) -> None:
    """The app forgets on a restart; the frame's setting has not changed."""
    fake_app.status = status_body(version="0.2.0", may_manage=True)
    await _setup(hass, entry)
    assert hass.states.get(MAY_MANAGE).state == STATE_ON
    fake_app.status = status_body(version="0.2.0", may_manage=None)
    await entry.runtime_data.status.async_refresh()
    await hass.async_block_till_done(wait_background_tasks=True)
    assert hass.states.get(MAY_MANAGE).state == STATE_ON


async def test_may_manage_follows_an_info_poll(
    hass: HomeAssistant,
    fake_app: FakeApp,
    entry: MockConfigEntry,
    freezer: FrozenDateTimeFactory,
) -> None:
    """Without waiting for the next status poll (60 s); the status refresh
    after setup's info poll holds the next one for its 10 s cooldown."""
    fake_app.status = status_body(version="0.2.0", may_manage=None)
    fake_app.info_errors = [error("unreachable", 504)]
    await _setup(hass, entry)
    assert hass.states.get(MAY_MANAGE).state == STATE_UNKNOWN
    fake_app.status = status_body(version="0.2.0", may_manage=True)
    assert await async_setup_component(hass, "homeassistant", {})
    await hass.services.async_call(
        "homeassistant",
        "update_entity",
        {"entity_id": "binary_sensor.frame1_reachable"},
        blocking=True,
    )
    freezer.tick(timedelta(seconds=11))
    async_fire_time_changed(hass)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert hass.states.get(MAY_MANAGE).state == STATE_ON


async def test_a_fresh_answer_replaces_a_restored_one(
    hass: HomeAssistant, fake_app: FakeApp, entry: MockConfigEntry
) -> None:
    mock_restore_cache_with_extra_data(
        hass, [(State(MAY_MANAGE, STATE_ON), {"is_on": True})]
    )
    fake_app.status = status_body(version="0.2.0", may_manage=False)
    await _setup(hass, entry)
    assert hass.states.get(MAY_MANAGE).state == STATE_OFF


@pytest.mark.parametrize(("saved", "state"), [(True, STATE_ON), (False, STATE_OFF)])
async def test_may_manage_survives_a_restart_while_the_app_is_down(
    hass: HomeAssistant,
    fake_app: FakeApp,
    entry: MockConfigEntry,
    saved: bool,
    state: str,
) -> None:
    """Also when HA saved the state as unavailable (the app was down): the
    answer is in the extra data."""
    mock_restore_cache_with_extra_data(
        hass, [(State(MAY_MANAGE, STATE_UNAVAILABLE), {"is_on": saved})]
    )
    fake_app.status = status_body(version="0.2.0", may_manage=None)
    fake_app.info_errors = [error("unreachable", 504)]
    await _setup(hass, entry)
    assert hass.states.get(MAY_MANAGE).state == state


async def test_may_manage_saves_its_answer_while_unavailable(
    hass: HomeAssistant, fake_app: FakeApp, entry: MockConfigEntry
) -> None:
    fake_app.status = status_body(version="0.2.0", may_manage=True)
    await _setup(hass, entry)
    assert fake_app.server is not None
    await fake_app.server.close()  # the app goes down
    await entry.runtime_data.status.async_refresh()
    await hass.async_block_till_done(wait_background_tasks=True)
    assert hass.states.get(MAY_MANAGE).state == STATE_UNAVAILABLE
    stored = {
        s.state.entity_id: s.extra_data
        for s in restore_state.async_get(hass).async_get_stored_states()
    }
    assert stored[MAY_MANAGE] is not None
    assert stored[MAY_MANAGE].as_dict() == {"is_on": True}


async def test_may_manage_is_unknown_with_nothing_restored(
    hass: HomeAssistant, fake_app: FakeApp, entry: MockConfigEntry
) -> None:
    mock_restore_cache(hass, [State(MAY_MANAGE, STATE_UNAVAILABLE)])
    fake_app.status = status_body(version="0.2.0", may_manage=None)
    await _setup(hass, entry)
    assert hass.states.get(MAY_MANAGE).state == STATE_UNKNOWN


# Send returns the frame, and the last id is kept


async def test_send_returns_frame_and_sets_photo_id(
    hass: HomeAssistant, setup: MockConfigEntry, fake_app: FakeApp
) -> None:
    with patch(
        "custom_components.unframeo.services.camera.async_get_image",
        return_value=Image(content_type="image/jpeg", content=JPEG),
    ):
        response = await hass.services.async_call(
            DOMAIN,
            "send",
            {"camera_entity_id": "camera.door"},
            blocking=True,
            return_response=True,
        )
    assert response == {"id": PHOTO_ID, "frame": _device_id(hass)}
    await hass.async_block_till_done()
    assert hass.states.get(LAST_SENT).attributes["photo_id"] == PHOTO_ID


async def test_photo_id_is_restored(
    hass: HomeAssistant, entry: MockConfigEntry
) -> None:
    mock_restore_cache(
        hass,
        [
            State(
                LAST_SENT,
                "2026-12-10T10:00:00+00:00",
                {"photo_id": 1765190400999},
            )
        ],
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert hass.states.get(LAST_SENT).attributes["photo_id"] == 1765190400999


# services.yaml and translations


def test_delete_is_described() -> None:
    services = yaml.safe_load((COMPONENT / "services.yaml").read_text())
    assert set(services["delete"]["fields"]) == {"frame", "ids"}
    assert "object" in services["delete"]["fields"]["ids"]["selector"]
    strings = (COMPONENT / "strings.json").read_text()
    assert '"delete"' in strings
