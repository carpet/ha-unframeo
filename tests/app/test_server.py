"""Tests for the app's HTTP API and Ingress page."""

from __future__ import annotations

import asyncio
from pathlib import Path
import re
from typing import Any

from aiohttp import FormData
from aiohttp.test_utils import TestClient
from conftest import CONFIG_ONE_FRAME, Fake, response
import pytest

from unframeo_app.server import create_app

TOKEN = "synthetic-token-0123456789"
INSTANCE_ID = "0f0e0d0c0b0a09080706050403020100"
AUTH = {"Authorization": f"Bearer {TOKEN}"}
STATIC = (
    Path(__file__).parents[2] / "unframeo/rootfs/app/unframeo_app/static/index.html"
)


@pytest.fixture
def make_client(fake: Fake, aiohttp_client: Any, tmp_path: Path):
    async def make(*, ingress: bool = False, **kwargs: Any) -> TestClient:
        kwargs.setdefault("unframeo", fake.unframeo())
        kwargs.setdefault("client_name", "Home Assistant")
        app = create_app(
            token=TOKEN,
            instance_id=INSTANCE_ID,
            version="0.1.0",
            # The test client connects from loopback, so this makes it Ingress.
            ingress_ip="127.0.0.1" if ingress else "172.30.32.2",
            upload_dir=tmp_path / "uploads",
            **kwargs,
        )
        return await aiohttp_client(app)

    return make


def _photo(data: bytes = b"\xff\xd8\xffdata", **fields: str) -> FormData:
    form = FormData()
    for key, value in fields.items():
        form.add_field(key, value)
    form.add_field("file", data, filename="holiday.JPG", content_type="image/jpeg")
    return form


# Authentication


async def test_valid_token(make_client) -> None:
    client = await make_client()
    resp = await client.get("/api/status", headers=AUTH)
    assert resp.status == 200


@pytest.mark.parametrize(
    "headers",
    [{}, {"Authorization": "Bearer wrong"}, {"Authorization": TOKEN}],
    ids=["missing", "wrong", "no-scheme"],
)
async def test_loopback_needs_token(make_client, headers: dict[str, str]) -> None:
    client = await make_client()
    resp = await client.get("/api/status", headers=headers)
    assert resp.status == 401
    assert (await resp.json())["code"] == "unauthorised"


async def test_ingress_needs_no_token(make_client) -> None:
    client = await make_client(ingress=True)
    resp = await client.get("/api/status")
    assert resp.status == 200


@pytest.mark.parametrize(
    ("method", "path"), [("POST", "/api/discover"), ("GET", "/api/token")]
)
async def test_ingress_only_endpoints_refuse_token_clients(
    make_client, method: str, path: str
) -> None:
    client = await make_client()
    resp = await client.request(method, path, headers=AUTH)
    assert resp.status == 403
    assert (await resp.json())["code"] == "ingress_only"


async def test_token_from_ingress(make_client) -> None:
    client = await make_client(ingress=True)
    resp = await client.get("/api/token")
    assert await resp.json() == {"token": TOKEN}


# Status


async def test_status_unpaired(make_client) -> None:
    client = await make_client()
    resp = await client.get("/api/status", headers=AUTH)
    assert await resp.json() == {
        "instance_id": INSTANCE_ID,
        "version": "0.1.0",
        "paired": False,
        "frames": [],
        "default_frame": None,
        "client_name": None,
        "busy": False,
        "photos_changed": None,
    }


async def test_status_paired_does_not_run_unframeo(make_client, fake: Fake) -> None:
    fake.write_config()
    client = await make_client()
    body = await (await client.get("/api/status", headers=AUTH)).json()
    assert body["frames"] == [
        {
            "name": "frame1",
            "peer_id": "0123456789abcdef",
            "paired_at": "2026-12-08T10:00:00Z",
            "may_manage": None,  # unknown until info, permission or delete
        }
    ]
    assert body["default_frame"] == "frame1"
    assert fake.calls() == []


async def test_status_corrupt_config(make_client, fake: Fake) -> None:
    fake.write_config("{oops")
    client = await make_client()
    resp = await client.get("/api/status", headers=AUTH)
    assert resp.status == 502
    assert (await resp.json())["code"] == "failed"


# Pair, name, forget


async def test_pair_then_names_the_client(make_client, fake: Fake) -> None:
    fake.script(
        pair=response("pair_ok", write_config=CONFIG_ONE_FRAME),
        name=response("name_ok"),
    )
    client = await make_client()
    resp = await client.post(
        "/api/pair", json={"code": "123456", "name": "kitchen"}, headers=AUTH
    )
    assert resp.status == 200
    assert await resp.json() == {"frame": "frame1"}
    pair, name = fake.calls()
    assert pair["command"] == "pair"
    assert pair["flags"]["-frame"] == "kitchen"
    assert name["command"] == "name"
    assert name["args"] == ["Home Assistant"]


async def test_pair_refuses_a_name_already_paired(make_client, fake: Fake) -> None:
    fake.write_config()
    client = await make_client()
    resp = await client.post(
        "/api/pair", json={"code": "123456", "name": "frame1"}, headers=AUTH
    )
    assert resp.status == 409
    assert (await resp.json())["code"] == "name_taken"
    assert fake.calls() == []


async def test_pair_succeeds_when_naming_the_client_fails(
    make_client, fake: Fake
) -> None:
    fake.script(
        pair=response("pair_ok", write_config=CONFIG_ONE_FRAME),
        name={"exit": 1, "stdout": "", "stderr": "unframeo: config: disk full\n"},
    )
    client = await make_client()
    resp = await client.post("/api/pair", json={"code": "123456"}, headers=AUTH)
    assert resp.status == 200
    body = await resp.json()
    assert body["frame"] == "frame1"
    assert "disk full" in body["warning"]


async def test_pair_skips_naming_with_a_blank_client_name(
    make_client, fake: Fake
) -> None:
    fake.script(pair=response("pair_ok", write_config=CONFIG_ONE_FRAME))
    client = await make_client(client_name="  ")
    resp = await client.post("/api/pair", json={"code": "123456"}, headers=AUTH)
    assert await resp.json() == {"frame": "frame1"}
    assert [c["command"] for c in fake.calls()] == ["pair"]


async def test_pair_bad_code(make_client, fake: Fake) -> None:
    fake.script(pair=response("pair_bad_grid_code"))
    client = await make_client()
    resp = await client.post("/api/pair", json={"code": "1"}, headers=AUTH)
    assert resp.status == 400
    body = await resp.json()
    assert body["code"] == "bad_code"
    assert "codes expire" in body["error"]


@pytest.mark.parametrize(
    "body", [{}, {"code": ""}, {"code": 123456}, {"code": "1", "name": 3}]
)
async def test_pair_validates_body(make_client, fake: Fake, body: Any) -> None:
    client = await make_client()
    resp = await client.post("/api/pair", json=body, headers=AUTH)
    assert resp.status == 400
    assert (await resp.json())["code"] == "bad_request"
    assert fake.calls() == []


async def test_bad_json(make_client) -> None:
    client = await make_client()
    resp = await client.post("/api/pair", data=b"{", headers=AUTH)
    assert resp.status == 400
    assert (await resp.json())["code"] == "bad_request"


async def test_name(make_client, fake: Fake) -> None:
    fake.write_config()
    fake.script(name=response("name_ok"))
    client = await make_client()
    resp = await client.post("/api/name", json={"name": "Kitchen HA"}, headers=AUTH)
    assert resp.status == 200
    (call,) = fake.calls()
    assert call["args"] == ["Kitchen HA"]


async def test_name_not_paired(make_client) -> None:
    client = await make_client()
    resp = await client.post("/api/name", json={"name": "x"}, headers=AUTH)
    assert resp.status == 409
    assert (await resp.json())["code"] == "not_paired"


async def test_forget_reminds_about_the_frame(make_client, fake: Fake) -> None:
    fake.write_config()
    fake.script(forget=response("forget_ok"))
    client = await make_client()
    resp = await client.post("/api/forget", json={"frame": "frame1"}, headers=AUTH)
    assert resp.status == 200
    body = await resp.json()
    assert body["forgotten"] == "frame1"
    assert "on the frame" in body["note"]


# Info


async def test_info(make_client, fake: Fake) -> None:
    fake.write_config()
    fake.script(info=response("info_local"))
    client = await make_client()
    resp = await client.get("/api/info", params={"frame": "frame1"}, headers=AUTH)
    assert resp.status == 200
    body = await resp.json()
    assert body["reached_over"] == "local"
    assert body["screen"] == [1280, 800]
    (call,) = fake.calls()
    assert call["flags"]["-frame"] == "frame1"


@pytest.mark.parametrize(
    ("fixture", "status", "code"),
    [
        ("did_not_answer", 504, "unreachable"),
        ("deadline", 504, "timeout"),
        ("refused", 409, "unpaired_on_frame"),
        ("not_authorised", 403, "not_authorised"),
        ("unknown_failure", 502, "failed"),
    ],
)
async def test_info_errors(
    make_client, fake: Fake, fixture: str, status: int, code: str
) -> None:
    fake.write_config()
    fake.script(info=response(fixture))
    client = await make_client()
    resp = await client.get("/api/info", headers=AUTH)
    assert resp.status == status
    assert (await resp.json())["code"] == code


async def test_busy_is_503_with_retry_after(make_client, fake: Fake) -> None:
    fake.write_config()
    fake.script(info=response("info_local", sleep=1.5))
    unframeo = fake.unframeo()
    client = await make_client(unframeo=unframeo)
    running = asyncio.create_task(unframeo.info())
    await asyncio.sleep(0.1)
    resp = await client.get("/api/info", headers=AUTH)
    assert resp.status == 503
    assert resp.headers["Retry-After"] == "5"
    assert (await resp.json())["code"] == "busy"
    running.cancel()
    with pytest.raises(asyncio.CancelledError):
        await running


# Send


async def test_send(make_client, fake: Fake, tmp_path: Path) -> None:
    fake.write_config()
    fake.script(send=response("send_ok"))
    client = await make_client()
    resp = await client.post(
        "/api/send",
        data=_photo(taken="1700000000000", caption="Beach", fit="true", frame="frame1"),
        headers=AUTH,
    )
    assert resp.status == 200
    assert await resp.json() == {"id": 1765190400123, "frame": "frame1"}
    (call,) = fake.calls()
    (path,) = call["args"]
    assert path.endswith(".jpg")
    assert call["mtimes"][path] == 1700000000.0
    assert call["flags"]["-caption"] == "Beach"
    assert call["flags"]["-fit"] is True
    assert call["flags"]["-frame"] == "frame1"
    assert not Path(path).exists()
    assert list((tmp_path / "uploads").iterdir()) == []


async def test_send_without_options(make_client, fake: Fake) -> None:
    fake.write_config()
    fake.script(send=response("send_ok"))
    client = await make_client()
    resp = await client.post("/api/send", data=_photo(), headers=AUTH)
    assert resp.status == 200
    (call,) = fake.calls()
    for flag in ("-caption", "-fit", "-frame"):
        assert flag not in call["flags"]


async def test_send_over_one_mebibyte(make_client, fake: Fake) -> None:
    fake.write_config()
    fake.script(send=response("send_ok"))
    client = await make_client()
    data = b"\xff\xd8" + b"x" * (3 * 1024 * 1024)
    resp = await client.post("/api/send", data=_photo(data), headers=AUTH)
    assert resp.status == 200
    (call,) = fake.calls()
    assert call["sizes"][call["args"][0]] == len(data)


async def test_send_over_limit(make_client, fake: Fake, tmp_path: Path) -> None:
    fake.write_config()
    client = await make_client(max_upload=1024)
    resp = await client.post("/api/send", data=_photo(b"x" * 2048), headers=AUTH)
    assert resp.status == 413
    assert (await resp.json())["code"] == "too_large"
    assert fake.calls() == []
    assert list((tmp_path / "uploads").iterdir()) == []


@pytest.mark.parametrize(
    ("filename", "content_type", "suffix"),
    [
        ("a.png", "application/octet-stream", ".png"),
        ("a.jpeg", "image/jpeg", ".jpg"),
        ("img.php", "image/webp", ".webp"),
        ("noext", "image/heic", ".heic"),
        ("noext", "application/octet-stream", ".jpg"),
    ],
)
async def test_send_extension(
    make_client, fake: Fake, filename: str, content_type: str, suffix: str
) -> None:
    fake.write_config()
    fake.script(send=response("send_ok"))
    client = await make_client()
    form = FormData()
    form.add_field("file", b"data", filename=filename, content_type=content_type)
    resp = await client.post("/api/send", data=form, headers=AUTH)
    assert resp.status == 200
    (call,) = fake.calls()
    assert call["args"][0].endswith(suffix)


@pytest.mark.parametrize(
    "fields",
    [
        {"taken": "yesterday"},
        {"taken": "-5"},
        {"taken": "9" * 25},
        {"taken": "9" * 400},
        {"fit": "maybe"},
    ],
)
async def test_send_validates_fields(
    make_client, fake: Fake, fields: dict[str, str]
) -> None:
    fake.write_config()
    client = await make_client()
    resp = await client.post("/api/send", data=_photo(**fields), headers=AUTH)
    assert resp.status == 400
    assert (await resp.json())["code"] == "bad_request"
    assert fake.calls() == []


async def test_send_field_over_4_kib(make_client, fake: Fake) -> None:
    fake.write_config()
    client = await make_client()
    resp = await client.post("/api/send", data=_photo(caption="x" * 4097), headers=AUTH)
    assert resp.status == 400
    assert (await resp.json())["code"] == "bad_request"
    assert fake.calls() == []


async def test_send_field_over_one_mebibyte_is_not_buffered(
    make_client, fake: Fake
) -> None:
    fake.write_config()
    client = await make_client()
    resp = await client.post(
        "/api/send", data=_photo(caption="x" * (2 * 1024 * 1024)), headers=AUTH
    )
    assert resp.status == 413
    assert fake.calls() == []


async def test_send_multipart_without_boundary(make_client, fake: Fake) -> None:
    fake.write_config()
    client = await make_client()
    resp = await client.post(
        "/api/send",
        data=b"x",
        headers={**AUTH, "Content-Type": "multipart/form-data"},
    )
    assert resp.status == 400
    assert (await resp.json())["code"] == "bad_request"


async def test_send_needs_a_file(make_client, fake: Fake) -> None:
    fake.write_config()
    client = await make_client()
    form = FormData()
    form.add_field("caption", "hi")
    form.add_field("dummy", b"", filename="x", content_type="image/jpeg")
    resp = await client.post("/api/send", data=form, headers=AUTH)
    assert resp.status == 400
    assert (await resp.json())["code"] == "bad_request"


async def test_send_empty_file(make_client, fake: Fake) -> None:
    fake.write_config()
    client = await make_client()
    resp = await client.post("/api/send", data=_photo(b""), headers=AUTH)
    assert resp.status == 400
    assert fake.calls() == []


async def test_send_not_multipart(make_client, fake: Fake) -> None:
    fake.write_config()
    client = await make_client()
    resp = await client.post("/api/send", json={"file": "x"}, headers=AUTH)
    assert resp.status == 400


async def test_send_failure_removes_upload(
    make_client, fake: Fake, tmp_path: Path
) -> None:
    fake.write_config()
    fake.script(send=response("did_not_answer"))
    client = await make_client()
    resp = await client.post("/api/send", data=_photo(), headers=AUTH)
    assert resp.status == 504
    assert list((tmp_path / "uploads").iterdir()) == []


async def test_send_not_paired_skips_upload(make_client, fake: Fake) -> None:
    client = await make_client()
    resp = await client.post("/api/send", data=_photo(), headers=AUTH)
    assert resp.status == 409
    assert (await resp.json())["code"] == "not_paired"


# Discover


async def test_discover(make_client, fake: Fake) -> None:
    fake.script(discover=response("discover_none"))
    client = await make_client(ingress=True)
    resp = await client.post("/api/discover")
    assert resp.status == 200
    assert "No frame answered" in (await resp.json())["output"]


# Ingress page


async def test_index_served_to_ingress(make_client) -> None:
    client = await make_client(ingress=True)
    resp = await client.get("/")
    assert resp.status == 200
    assert resp.content_type == "text/html"


async def test_index_needs_auth_from_elsewhere(make_client) -> None:
    client = await make_client()
    resp = await client.get("/")
    assert resp.status == 401


def test_index_uses_relative_urls_only() -> None:
    html = STATIC.read_text()
    assert not re.search(r"""(?:src|href|action)\s*=\s*["']/""", html)
    assert not re.search(r"""fetch\(\s*[`"']/""", html)
    assert not re.search(r"""https?://""", html)
    for path in (
        "api/status",
        "api/pair",
        "api/forget",
        "api/name",
        "api/token",
        "api/photos",
        "api/previews",
        "api/hide",
        "api/show",
        "api/delete",
    ):
        assert f'"{path}' in html or f"'{path}" in html or f"`{path}" in html


async def test_unknown_route(make_client) -> None:
    client = await make_client()
    resp = await client.get("/api/nope", headers=AUTH)
    assert resp.status == 404
