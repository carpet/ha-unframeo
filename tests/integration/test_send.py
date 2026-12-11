"""Tests for the unframeo.send action."""

from __future__ import annotations

import os
from pathlib import Path
from unittest.mock import patch

from aiohttp import web
from conftest import PEER_ID, PHOTO_ID, FakeApp, error
from homeassistant.components.camera import Image
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import device_registry as dr
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry
import voluptuous as vol

from custom_components.unframeo import services
from custom_components.unframeo.const import DOMAIN

JPEG = b"\xff\xd8\xff\xe0" + b"\x00\x10JFIF" + b"\x01" * 32
LAST_MODIFIED = "Wed, 15 Nov 2023 22:13:20 GMT"  # 1700086400 s


async def _send(hass: HomeAssistant, data: dict, **kwargs):
    return await hass.services.async_call(DOMAIN, "send", data, blocking=True, **kwargs)


def _serve(fake_app: FakeApp, name: str, body: bytes, **headers: str) -> str:
    async def handler(request: web.Request) -> web.Response:
        return web.Response(body=body, headers=headers)

    fake_app.files[name] = handler
    return f"{fake_app.url}/files/{name}"


# File


async def test_send_file(
    hass: HomeAssistant, setup: MockConfigEntry, fake_app: FakeApp, tmp_path: Path
) -> None:
    photo = tmp_path / "beach.jpg"
    photo.write_bytes(JPEG)
    os.utime(photo, (1700000000, 1700000000))
    hass.config.allowlist_external_dirs = {str(tmp_path)}
    response = await _send(
        hass,
        {"file": str(photo), "caption": "Beach", "fit": True},
        return_response=True,
    )
    # The frame comes back as its device id, for unframeo.delete (15.5).
    registry = dr.async_get(hass)
    (device,) = [
        d
        for d in dr.async_entries_for_config_entry(registry, setup.entry_id)
        if (DOMAIN, PEER_ID) in d.identifiers
    ]
    assert response == {"id": PHOTO_ID, "frame": device.id}
    (upload,) = fake_app.uploads
    assert upload.data == JPEG
    assert upload.filename == "beach.jpg"
    assert upload.content_type == "image/jpeg"
    assert upload.fields == {
        "taken": "1700000000000",
        "caption": "Beach",
        "fit": "true",
    }


async def test_send_file_not_allowed(
    hass: HomeAssistant, setup: MockConfigEntry, fake_app: FakeApp, tmp_path: Path
) -> None:
    photo = tmp_path / "beach.jpg"
    photo.write_bytes(JPEG)
    hass.config.allowlist_external_dirs = set()
    with pytest.raises(ServiceValidationError):
        await _send(hass, {"file": str(photo)})
    assert fake_app.uploads == []


async def test_send_file_missing(
    hass: HomeAssistant, setup: MockConfigEntry, tmp_path: Path
) -> None:
    hass.config.allowlist_external_dirs = {str(tmp_path)}
    with pytest.raises(ServiceValidationError):
        await _send(hass, {"file": str(tmp_path / "nope.jpg")})


async def test_send_file_too_large(
    hass: HomeAssistant, setup: MockConfigEntry, fake_app: FakeApp, tmp_path: Path
) -> None:
    photo = tmp_path / "big.jpg"
    photo.write_bytes(JPEG * 10)
    hass.config.allowlist_external_dirs = {str(tmp_path)}
    with (
        patch.object(services, "MAX_BYTES", 100),
        pytest.raises(ServiceValidationError),
    ):
        await _send(hass, {"file": str(photo)})
    assert fake_app.uploads == []


async def test_send_file_blank(
    hass: HomeAssistant, setup: MockConfigEntry, fake_app: FakeApp
) -> None:
    with pytest.raises(vol.Invalid, match="file must not be empty"):
        await _send(hass, {"file": ""})
    assert fake_app.uploads == []


@pytest.mark.parametrize(
    ("name", "content"),
    [("notes.txt", JPEG), ("clip.mp4", JPEG), ("beach.jpg", b"just some text\n")],
)
async def test_send_file_not_a_picture(
    hass: HomeAssistant,
    setup: MockConfigEntry,
    fake_app: FakeApp,
    tmp_path: Path,
    name: str,
    content: bytes,
) -> None:
    path = tmp_path / name
    path.write_bytes(content)
    hass.config.allowlist_external_dirs = {str(tmp_path)}
    with pytest.raises(ServiceValidationError, match="not a picture"):
        await _send(hass, {"file": str(path)})
    assert fake_app.uploads == []


# URL


async def test_send_url(
    hass: HomeAssistant, setup: MockConfigEntry, fake_app: FakeApp
) -> None:
    url = _serve(
        fake_app,
        "pic",
        JPEG,
        **{"Content-Type": "image/jpeg", "Last-Modified": LAST_MODIFIED},
    )
    await _send(hass, {"url": url})
    (upload,) = fake_app.uploads
    assert upload.data == JPEG
    assert upload.content_type == "image/jpeg"
    assert upload.fields["taken"] == "1700086400000"


async def test_send_url_without_last_modified(
    hass: HomeAssistant, setup: MockConfigEntry, fake_app: FakeApp
) -> None:
    url = _serve(fake_app, "a.png", b"\x89PNG\r\n\x1a\n" + b"\x00" * 16)
    await _send(hass, {"url": url})
    (upload,) = fake_app.uploads
    assert "taken" not in upload.fields
    assert upload.filename == "a.png"


async def test_send_url_text_header_refused(
    hass: HomeAssistant, setup: MockConfigEntry, fake_app: FakeApp
) -> None:
    url = _serve(fake_app, "page", JPEG, **{"Content-Type": "text/html"})
    with pytest.raises(HomeAssistantError, match="not a picture"):
        await _send(hass, {"url": url})
    assert fake_app.uploads == []


async def test_send_url_text_body_refused(
    hass: HomeAssistant, setup: MockConfigEntry, fake_app: FakeApp
) -> None:
    url = _serve(
        fake_app,
        "img.jpg",
        b"<!DOCTYPE html><html>login</html>",
        **{"Content-Type": "image/jpeg"},
    )
    with pytest.raises(HomeAssistantError, match="not a picture"):
        await _send(hass, {"url": url})
    assert fake_app.uploads == []


async def test_send_url_video_refused(
    hass: HomeAssistant, setup: MockConfigEntry, fake_app: FakeApp
) -> None:
    url = _serve(fake_app, "clip", JPEG, **{"Content-Type": "video/mp4"})
    with pytest.raises(HomeAssistantError, match="not a picture"):
        await _send(hass, {"url": url})
    assert fake_app.uploads == []


async def test_send_url_errors_hide_credentials(
    hass: HomeAssistant, setup: MockConfigEntry, fake_app: FakeApp
) -> None:
    async def gone(request: web.Request) -> web.Response:
        return web.Response(status=404)

    fake_app.files["gone"] = gone
    url = fake_app.url.replace("://", "://user:hunter2@") + "/files/gone?token=s3cret"
    with pytest.raises(HomeAssistantError) as err:
        await _send(hass, {"url": url})
    assert "404" in str(err.value)
    assert "hunter2" not in str(err.value)
    assert "s3cret" not in str(err.value)
    assert "user@" not in str(err.value)


async def test_send_url_connection_error_hides_credentials(
    hass: HomeAssistant, setup: MockConfigEntry, socket_enabled: None
) -> None:
    with pytest.raises(HomeAssistantError) as err:
        await _send(hass, {"url": "http://user:hunter2@127.0.0.1:9/a.jpg?token=s3cret"})
    assert "hunter2" not in str(err.value)
    assert "s3cret" not in str(err.value)


async def test_send_url_too_large(
    hass: HomeAssistant, setup: MockConfigEntry, fake_app: FakeApp
) -> None:
    url = _serve(fake_app, "big", JPEG * 10, **{"Content-Type": "image/jpeg"})
    with (
        patch.object(services, "MAX_BYTES", 100),
        pytest.raises(HomeAssistantError, match="larger than"),
    ):
        await _send(hass, {"url": url})
    assert fake_app.uploads == []


async def test_send_url_http_error(
    hass: HomeAssistant, setup: MockConfigEntry, fake_app: FakeApp
) -> None:
    async def gone(request: web.Request) -> web.Response:
        return web.Response(status=404)

    fake_app.files["gone"] = gone
    with pytest.raises(HomeAssistantError, match="404"):
        await _send(hass, {"url": f"{fake_app.url}/files/gone"})


# Camera


async def test_send_camera(
    hass: HomeAssistant, setup: MockConfigEntry, fake_app: FakeApp
) -> None:
    with patch(
        "custom_components.unframeo.services.camera.async_get_image",
        return_value=Image(content_type="image/jpeg", content=JPEG),
    ) as get_image:
        await _send(hass, {"camera_entity_id": "camera.front_door"})
    get_image.assert_awaited_once()
    assert get_image.await_args.args[1] == "camera.front_door"
    (upload,) = fake_app.uploads
    assert upload.data == JPEG
    assert upload.content_type == "image/jpeg"
    assert "taken" not in upload.fields


async def test_send_camera_failure(
    hass: HomeAssistant, setup: MockConfigEntry, fake_app: FakeApp
) -> None:
    with (
        patch(
            "custom_components.unframeo.services.camera.async_get_image",
            side_effect=HomeAssistantError("Unable to get image"),
        ),
        pytest.raises(HomeAssistantError),
    ):
        await _send(hass, {"camera_entity_id": "camera.front_door"})
    assert fake_app.uploads == []


# Targeting, validation, errors


async def test_send_to_frame_device(
    hass: HomeAssistant, setup: MockConfigEntry, fake_app: FakeApp
) -> None:
    device = dr.async_get(hass).async_get_device_by_identifier(
        (DOMAIN, PEER_ID), setup.entry_id
    )
    assert device is not None
    url = _serve(fake_app, "pic", JPEG, **{"Content-Type": "image/jpeg"})
    await _send(hass, {"url": url, "frame": device.id})
    (upload,) = fake_app.uploads
    assert upload.fields["frame"] == "frame1"


async def test_send_to_unknown_device(
    hass: HomeAssistant, setup: MockConfigEntry, fake_app: FakeApp
) -> None:
    url = _serve(fake_app, "pic", JPEG, **{"Content-Type": "image/jpeg"})
    with pytest.raises(ServiceValidationError):
        await _send(hass, {"url": url, "frame": "not-a-device"})


@pytest.mark.parametrize(
    "data",
    [
        {},
        {"file": "/a.jpg", "url": "http://127.0.0.1/a.jpg"},
        {"url": "http://127.0.0.1/a.jpg", "camera_entity_id": "camera.x"},
    ],
)
async def test_send_needs_exactly_one_source(
    hass: HomeAssistant, setup: MockConfigEntry, data: dict
) -> None:
    with pytest.raises(vol.Invalid, match=r"exactly one|one of"):
        await _send(hass, data)


async def test_send_retries_once_on_busy(
    hass: HomeAssistant, setup: MockConfigEntry, fake_app: FakeApp
) -> None:
    fake_app.send_errors = [error("busy", 503, retry_after=0)]
    url = _serve(fake_app, "pic", JPEG, **{"Content-Type": "image/jpeg"})
    await _send(hass, {"url": url})
    assert len(fake_app.uploads) == 2


async def test_send_failure_raises(
    hass: HomeAssistant, setup: MockConfigEntry, fake_app: FakeApp
) -> None:
    fake_app.send_errors = [error("unreachable", 504)]
    url = _serve(fake_app, "pic", JPEG, **{"Content-Type": "image/jpeg"})
    with pytest.raises(HomeAssistantError, match="synthetic unreachable"):
        await _send(hass, {"url": url})
    assert hass.states.get("binary_sensor.frame1_reachable").state == "off"


async def test_send_without_loaded_entry(hass: HomeAssistant, fake_app) -> None:
    from homeassistant.setup import async_setup_component

    assert await async_setup_component(hass, DOMAIN, {})
    url = _serve(fake_app, "pic", JPEG, **{"Content-Type": "image/jpeg"})
    with pytest.raises(ServiceValidationError):
        await _send(hass, {"url": url})
