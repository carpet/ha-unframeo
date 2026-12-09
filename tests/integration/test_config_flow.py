"""Tests for the config and options flows."""

from __future__ import annotations

from conftest import INSTANCE_ID, TOKEN, FakeApp
from homeassistant import config_entries
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers.service_info.hassio import HassioServiceInfo
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.unframeo.const import (
    CONF_INFO_INTERVAL,
    CONF_TOKEN,
    CONF_URL,
    DOMAIN,
)


def _discovery(fake_app: FakeApp, token: str = TOKEN) -> HassioServiceInfo:
    host, port = fake_app.url.removeprefix("http://").split(":")
    return HassioServiceInfo(
        config={
            "host": host,
            "port": int(port),
            "token": token,
            "instance_id": INSTANCE_ID,
        },
        name="Frameo (unframeo)",
        slug="local_unframeo",
        uuid="synthetic-uuid",
    )


async def test_user_step(hass: HomeAssistant, fake_app: FakeApp) -> None:
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    assert result["type"] is FlowResultType.FORM
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_URL: fake_app.url, CONF_TOKEN: TOKEN}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"] == {CONF_URL: fake_app.url, CONF_TOKEN: TOKEN}
    assert result["result"].unique_id == INSTANCE_ID


async def test_user_step_not_the_app(hass: HomeAssistant, fake_app: FakeApp) -> None:
    fake_app.status = {"something": "else"}
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_URL: fake_app.url, CONF_TOKEN: TOKEN}
    )
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "unknown"}


async def test_user_step_bad_token(hass: HomeAssistant, fake_app: FakeApp) -> None:
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_URL: fake_app.url, CONF_TOKEN: "wrong"}
    )
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "invalid_auth"}


async def test_user_step_cannot_connect(
    hass: HomeAssistant, socket_enabled: None
) -> None:
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_URL: "http://127.0.0.1:9", CONF_TOKEN: TOKEN}
    )
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "cannot_connect"}


async def test_user_step_already_configured(
    hass: HomeAssistant, fake_app: FakeApp, entry: MockConfigEntry
) -> None:
    entry.add_to_hass(hass)
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_URL: fake_app.url, CONF_TOKEN: TOKEN}
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"


async def test_hassio_discovery(hass: HomeAssistant, fake_app: FakeApp) -> None:
    result = await hass.config_entries.flow.async_init(
        DOMAIN,
        context={"source": config_entries.SOURCE_HASSIO},
        data=_discovery(fake_app),
    )
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "hassio_confirm"
    assert result["description_placeholders"] == {"addon": "Frameo (unframeo)"}
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"] == {CONF_URL: fake_app.url, CONF_TOKEN: TOKEN}
    assert result["result"].unique_id == INSTANCE_ID


async def test_hassio_discovery_updates_existing_entry(
    hass: HomeAssistant, fake_app: FakeApp
) -> None:
    old = MockConfigEntry(
        domain=DOMAIN,
        unique_id=INSTANCE_ID,
        data={CONF_URL: "http://127.0.0.1:1", CONF_TOKEN: "old-token"},
    )
    old.add_to_hass(hass)
    result = await hass.config_entries.flow.async_init(
        DOMAIN,
        context={"source": config_entries.SOURCE_HASSIO},
        data=_discovery(fake_app, token="new-token"),
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"
    assert old.data == {CONF_URL: fake_app.url, CONF_TOKEN: "new-token"}


async def test_hassio_discovery_cannot_connect(
    hass: HomeAssistant, socket_enabled: None
) -> None:
    info = HassioServiceInfo(
        config={"host": "127.0.0.1", "port": 9, "token": TOKEN, "instance_id": "x"},
        name="Frameo (unframeo)",
        slug="local_unframeo",
        uuid="synthetic-uuid",
    )
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_HASSIO}, data=info
    )
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "cannot_connect"


async def test_options_flow(hass: HomeAssistant, setup: MockConfigEntry) -> None:
    result = await hass.config_entries.options.async_init(setup.entry_id)
    assert result["type"] is FlowResultType.FORM
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {CONF_INFO_INTERVAL: 30}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert setup.options == {CONF_INFO_INTERVAL: 30}
