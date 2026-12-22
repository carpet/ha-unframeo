"""Tests for set-up, coordinators, entities and devices."""

from __future__ import annotations

import asyncio
from unittest.mock import patch

from aiohttp import web
from conftest import PEER_ID, FakeApp, error, status_body
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import STATE_OFF, STATE_ON, STATE_UNAVAILABLE, STATE_UNKNOWN
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr, entity_registry as er
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.unframeo.api import CannotConnect
from custom_components.unframeo.const import DOMAIN

REACHABLE = "binary_sensor.frame1_reachable"
LAST_SENT = "sensor.frame1_last_sent"
REACHED_OVER = "sensor.frame1_reached_over"


async def test_setup_creates_device_and_entities(
    hass: HomeAssistant, setup: MockConfigEntry, fake_app: FakeApp
) -> None:
    assert setup.state is ConfigEntryState.LOADED
    device = dr.async_get(hass).async_get_device_by_identifier(
        (DOMAIN, PEER_ID), setup.entry_id
    )
    assert device is not None
    assert device.name == "frame1"
    assert hass.states.get(REACHABLE).state == STATE_ON
    assert hass.states.get(LAST_SENT).state == STATE_UNKNOWN
    assert hass.states.get(REACHED_OVER).state == "local"
    assert fake_app.info_calls == ["frame1"]


async def test_reached_over_is_diagnostic(
    hass: HomeAssistant, setup: MockConfigEntry
) -> None:
    entity = er.async_get(hass).async_get(REACHED_OVER)
    assert entity is not None
    assert entity.entity_category == er.EntityCategory.DIAGNOSTIC


async def test_unreachable_frame(hass: HomeAssistant, fake_app: FakeApp, entry) -> None:
    fake_app.info_errors = [error("unreachable", 504)]
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert hass.states.get(REACHABLE).state == STATE_OFF
    assert hass.states.get(REACHED_OVER).state == STATE_UNKNOWN


async def test_busy_poll_keeps_previous_state(
    hass: HomeAssistant, setup: MockConfigEntry, fake_app: FakeApp
) -> None:
    fake_app.info_errors = [error("busy", 503, retry_after=0)]
    await setup.runtime_data.info.async_refresh()
    await hass.async_block_till_done()
    assert hass.states.get(REACHABLE).state == STATE_ON
    assert hass.states.get(REACHED_OVER).state == "local"


async def test_poll_after_unreachable_recovers(
    hass: HomeAssistant, setup: MockConfigEntry, fake_app: FakeApp
) -> None:
    fake_app.info_errors = [error("timeout", 504)]
    await setup.runtime_data.info.async_refresh()
    await hass.async_block_till_done()
    assert hass.states.get(REACHABLE).state == STATE_OFF
    fake_app.info["reached_over"] = "relay"
    await setup.runtime_data.info.async_refresh()
    await hass.async_block_till_done()
    assert hass.states.get(REACHABLE).state == STATE_ON
    assert hass.states.get(REACHED_OVER).state == "relay"


async def test_send_updates_reachable_and_last_sent(
    hass: HomeAssistant, setup: MockConfigEntry, fake_app: FakeApp
) -> None:
    fake_app.info_errors = [error("unreachable", 504)]
    await setup.runtime_data.info.async_refresh()
    await hass.async_block_till_done()
    assert hass.states.get(REACHABLE).state == STATE_OFF
    calls_before = len(fake_app.info_calls)

    fake_app.files["a.jpg"] = _jpeg
    await hass.services.async_call(
        DOMAIN,
        "send",
        {"url": f"{fake_app.url}/files/a.jpg"},
        blocking=True,
    )
    await hass.async_block_till_done()
    assert hass.states.get(REACHABLE).state == STATE_ON
    assert hass.states.get(LAST_SENT).state not in (STATE_UNKNOWN, STATE_UNAVAILABLE)
    # No info call after a send.
    assert len(fake_app.info_calls) == calls_before


async def test_app_unreachable_makes_entities_unavailable(
    hass: HomeAssistant, setup: MockConfigEntry, fake_app: FakeApp
) -> None:
    fake_app.status = {}  # unused: the server goes away instead
    assert fake_app.server is not None
    await fake_app.server.close()
    await setup.runtime_data.status.async_refresh()
    await setup.runtime_data.info.async_refresh()
    await hass.async_block_till_done()
    assert hass.states.get(REACHABLE).state == STATE_UNAVAILABLE


async def test_frame_sensors_return_when_the_app_comes_back(
    hass: HomeAssistant, setup: MockConfigEntry
) -> None:
    """An info poll that met the app restarting is not left until the next
    hourly poll: the next status poll that works asks again."""
    data = setup.runtime_data
    with patch.object(data.api, "info", side_effect=CannotConnect("restarting")):
        await data.info.async_refresh()
    assert hass.states.get(REACHABLE).state == STATE_UNAVAILABLE
    await data.status.async_refresh()
    await hass.async_block_till_done(wait_background_tasks=True)
    assert hass.states.get(REACHABLE).state == STATE_ON


async def test_one_retry_at_a_time(
    hass: HomeAssistant, setup: MockConfigEntry, fake_app: FakeApp
) -> None:
    """Status polls while a retry waits on a slow frame start no second one."""
    data = setup.runtime_data
    with patch.object(data.api, "info", side_effect=CannotConnect("restarting")):
        await data.info.async_refresh()
    calls = len(fake_app.info_calls)
    fake_app.info_gate = asyncio.Event()
    await data.status.async_refresh()
    for _ in range(10):
        await asyncio.sleep(0)
    await data.status.async_refresh()
    for _ in range(10):
        await asyncio.sleep(0)
    fake_app.info_gate.set()
    await hass.async_block_till_done(wait_background_tasks=True)
    assert len(fake_app.info_calls) == calls + 1


async def test_forgotten_frame_removes_device(
    hass: HomeAssistant, setup: MockConfigEntry, fake_app: FakeApp
) -> None:
    devices = dr.async_get(hass)
    assert (
        devices.async_get_device_by_identifier((DOMAIN, PEER_ID), setup.entry_id)
        is not None
    )
    fake_app.status = status_body(frames=[])
    await setup.runtime_data.status.async_refresh()
    await hass.async_block_till_done()
    assert (
        devices.async_get_device_by_identifier((DOMAIN, PEER_ID), setup.entry_id)
        is None
    )
    assert hass.states.get(REACHABLE) is None


async def test_new_frame_adds_device(
    hass: HomeAssistant, setup: MockConfigEntry, fake_app: FakeApp
) -> None:
    fake_app.status = status_body(frames=["frame1", "hall"])
    await setup.runtime_data.status.async_refresh()
    await hass.async_block_till_done()
    devices = dr.async_get(hass)
    assert (
        devices.async_get_device_by_identifier((DOMAIN, "hall-peer"), setup.entry_id)
        is not None
    )
    assert hass.states.get("binary_sensor.hall_reachable") is not None


async def test_unload(hass: HomeAssistant, setup: MockConfigEntry) -> None:
    assert await hass.config_entries.async_unload(setup.entry_id)
    await hass.async_block_till_done()
    assert setup.state is ConfigEntryState.NOT_LOADED


async def test_setup_does_not_wait_for_the_frames(
    hass: HomeAssistant, entry: MockConfigEntry, fake_app: FakeApp
) -> None:
    fake_app.info_gate = asyncio.Event()
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED
    assert hass.states.get(REACHABLE).state == STATE_UNKNOWN
    fake_app.info_gate.set()
    await hass.async_block_till_done(wait_background_tasks=True)
    assert hass.states.get(REACHABLE).state == STATE_ON


async def test_setup_retries_when_app_is_down(
    hass: HomeAssistant, entry: MockConfigEntry, fake_app: FakeApp
) -> None:
    assert fake_app.server is not None
    await fake_app.server.close()
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.SETUP_RETRY


async def _jpeg(request: web.Request) -> web.Response:
    return web.Response(body=b"\xff\xd8\xff\xe0data", content_type="image/jpeg")
