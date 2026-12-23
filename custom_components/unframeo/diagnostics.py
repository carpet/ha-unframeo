"""Diagnostics: counts only, no token, address, peer ids or mailbox login."""

from __future__ import annotations

from typing import Any

from homeassistant.core import HomeAssistant

from .const import (
    CONF_INFO_INTERVAL,
    CONF_SENDERS,
    CONF_TRUST_MAILBOX,
    CONF_TRUSTED_SERVER,
    DEFAULT_INFO_INTERVAL,
)
from .coordinator import UnframeoConfigEntry


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: UnframeoConfigEntry
) -> dict[str, Any]:
    data = entry.runtime_data
    status = data.status.data or {}
    states = (data.info.data or {}).values()
    return {
        "app_version": status.get("version"),
        "frames": len(data.status.frames()),
        "default_frame_set": bool(status.get("default_frame")),
        "app_busy": status.get("busy"),
        "reachable": sum(1 for s in states if s.reachable),
        "reached_over": sorted({s.reached_over for s in states if s.reached_over}),
        "status_ok": data.status.last_update_success,
        "info_ok": data.info.last_update_success,
        "info_interval_minutes": entry.options.get(
            CONF_INFO_INTERVAL, DEFAULT_INFO_INTERVAL
        ),
        # No server, username, password or addresses.
        "mailboxes": [
            {
                "trusted_server": m.subentry.data[CONF_TRUSTED_SERVER],
                "trust_mailbox": m.subentry.data[CONF_TRUST_MAILBOX],
                "allowed_senders": len(m.subentry.data[CONF_SENDERS]),
                "reachable": m.reachable,
            }
            for m in data.mailboxes.values()
        ],
    }
