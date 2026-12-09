"""Tests for the app API client (no Home Assistant needed)."""

from __future__ import annotations

import importlib.util
from pathlib import Path
import sys

from aiohttp import ClientSession
from conftest import INSTANCE_ID, PHOTO_ID, TOKEN, FakeApp, error
import pytest

from custom_components.unframeo.api import (
    INFO_TIMEOUT,
    SEND_TIMEOUT,
    CannotConnect,
    InvalidAuth,
    UnframeoApi,
    UnframeoApiError,
)


def _app_timeouts():
    """The app's Timeouts, loaded from its source (stdlib only)."""
    path = Path(__file__).parents[2] / "unframeo/rootfs/app/unframeo_app/cli.py"
    spec = importlib.util.spec_from_file_location("unframeo_app_cli", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module  # dataclasses need the module registered
    spec.loader.exec_module(module)
    return module.Timeouts()


def test_timeouts_outlast_the_app() -> None:
    t = _app_timeouts()
    assert t.user_lock_wait + t.send + t.kill_margin < SEND_TIMEOUT
    assert t.poll_lock_wait + t.info + t.kill_margin < INFO_TIMEOUT


async def test_status(fake_app: FakeApp) -> None:
    async with ClientSession() as session:
        status = await UnframeoApi(session, fake_app.url, TOKEN).status()
    assert status["instance_id"] == INSTANCE_ID


async def test_bad_token(fake_app: FakeApp) -> None:
    async with ClientSession() as session:
        with pytest.raises(InvalidAuth):
            await UnframeoApi(session, fake_app.url, "wrong").status()


async def test_cannot_connect(socket_enabled: None) -> None:
    async with ClientSession() as session:
        with pytest.raises(CannotConnect):
            await UnframeoApi(session, "http://127.0.0.1:9", TOKEN).status()


async def test_url_with_trailing_slash(fake_app: FakeApp) -> None:
    async with ClientSession() as session:
        api = UnframeoApi(session, fake_app.url + "/", TOKEN)
        assert (await api.status())["instance_id"] == INSTANCE_ID


async def test_info_passes_frame(fake_app: FakeApp) -> None:
    async with ClientSession() as session:
        info = await UnframeoApi(session, fake_app.url, TOKEN).info("frame1")
    assert info["reached_over"] == "local"
    assert fake_app.info_calls == ["frame1"]


async def test_info_does_not_retry_busy(fake_app: FakeApp) -> None:
    fake_app.info_errors = [error("busy", 503, retry_after=0)]
    async with ClientSession() as session:
        with pytest.raises(UnframeoApiError) as err:
            await UnframeoApi(session, fake_app.url, TOKEN).info()
    assert err.value.code == "busy"
    assert len(fake_app.info_calls) == 1


async def test_send_multipart(fake_app: FakeApp) -> None:
    async with ClientSession() as session:
        result = await UnframeoApi(session, fake_app.url, TOKEN).send(
            b"\xff\xd8\xffdata",
            filename="holiday.jpg",
            content_type="image/jpeg",
            taken_ms=1700000000000,
            caption="Beach",
            fit=True,
            frame="frame1",
        )
    assert result == {"id": PHOTO_ID, "frame": "frame1"}
    (upload,) = fake_app.uploads
    assert upload.data == b"\xff\xd8\xffdata"
    assert upload.filename == "holiday.jpg"
    assert upload.content_type == "image/jpeg"
    assert upload.fields == {
        "taken": "1700000000000",
        "caption": "Beach",
        "fit": "true",
        "frame": "frame1",
    }


async def test_send_omits_unset_fields(fake_app: FakeApp) -> None:
    async with ClientSession() as session:
        await UnframeoApi(session, fake_app.url, TOKEN).send(
            b"x", filename="a.jpg", content_type="image/jpeg"
        )
    (upload,) = fake_app.uploads
    assert upload.fields == {}


async def test_send_retries_once_on_busy(fake_app: FakeApp) -> None:
    fake_app.send_errors = [error("busy", 503, retry_after=0)]
    async with ClientSession() as session:
        result = await UnframeoApi(session, fake_app.url, TOKEN).send(
            b"x", filename="a.jpg", content_type="image/jpeg"
        )
    assert result["id"] == PHOTO_ID
    assert len(fake_app.uploads) == 2
    assert fake_app.uploads[1].data == b"x"


async def test_send_busy_twice_fails(fake_app: FakeApp) -> None:
    fake_app.send_errors = [error("busy", 503, retry_after=0) for _ in range(2)]
    async with ClientSession() as session:
        with pytest.raises(UnframeoApiError) as err:
            await UnframeoApi(session, fake_app.url, TOKEN).send(
                b"x", filename="a.jpg", content_type="image/jpeg"
            )
    assert err.value.code == "busy"
    assert len(fake_app.uploads) == 2


@pytest.mark.parametrize(
    ("code", "status"),
    [("unreachable", 504), ("not_paired", 409), ("failed", 502)],
)
async def test_send_error_codes(fake_app: FakeApp, code: str, status: int) -> None:
    fake_app.send_errors = [error(code, status)]
    async with ClientSession() as session:
        with pytest.raises(UnframeoApiError) as err:
            await UnframeoApi(session, fake_app.url, TOKEN).send(
                b"x", filename="a.jpg", content_type="image/jpeg"
            )
    assert err.value.code == code
    assert str(err.value) == f"synthetic {code}"
    assert len(fake_app.uploads) == 1
