"""Diagnostics must hold counts only."""

from __future__ import annotations

import json

from conftest import PEER_ID, TOKEN, FakeApp
from homeassistant.core import HomeAssistant
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.unframeo.diagnostics import (
    async_get_config_entry_diagnostics,
)


async def test_diagnostics_hold_no_secrets(
    hass: HomeAssistant, setup: MockConfigEntry, fake_app: FakeApp
) -> None:
    diag = await async_get_config_entry_diagnostics(hass, setup)
    text = json.dumps(diag)
    assert TOKEN not in text
    assert PEER_ID not in text
    assert fake_app.url not in text
    assert diag["frames"] == 1
    assert diag["app_version"] == "0.1.0"
    assert diag["reachable"] == 1
