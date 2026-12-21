"""Tests for /api/delete, /api/permission and the permission cache
(PLAN.md 15.4, 15.6). Written before the code."""

from __future__ import annotations

import asyncio
import dataclasses
import json
import os
from pathlib import Path
from typing import Any

from aiohttp.test_utils import TestClient
from conftest import CONFIG_ONE_FRAME, FAST, Fake, response
import pytest
from test_server import AUTH, INSTANCE_ID, TOKEN

from unframeo_app import server
from unframeo_app.cli import Timeouts
from unframeo_app.server import create_app

MAX_ID = 2**63 - 1
MIN_ID = -(2**63)  # phone-app photos have negative ids (step 0)


def fast(**extra: float) -> Timeouts:
    return dataclasses.replace(FAST, **{"delete": 2, "permission": 2, **extra})


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


def _info_out(*, view: bool, manage: bool) -> str:
    return (
        json.dumps(
            {
                "frame": "frame1",
                "via": "the local network at 192.168.1.50:41234",
                "name": "Kitchen",
                "screen_width": 1280,
                "screen_height": 800,
                "may_view": view,
                "may_manage": manage,
            }
        )
        + "\n"
    )


@pytest.fixture
def make_client(fake: Fake, aiohttp_client: Any, tmp_path: Path):
    async def make(*, ingress: bool = False, **kwargs: Any) -> TestClient:
        kwargs.setdefault("unframeo", fake.unframeo(timeouts=fast()))
        app = create_app(
            token=TOKEN,
            instance_id=INSTANCE_ID,
            version="0.2.0",
            client_name="Home Assistant",
            ingress_ip="127.0.0.1" if ingress else "172.30.32.2",
            upload_dir=tmp_path / "uploads",
            **kwargs,
        )
        return await aiohttp_client(app)

    return make


async def _wait_state(
    client: TestClient, *states: str, timeout: float = 5
) -> dict[str, Any]:
    deadline = asyncio.get_running_loop().time() + timeout
    while True:
        body = await (await client.get("/api/permission")).json()
        if body["state"] in states:
            return body
        if asyncio.get_running_loop().time() > deadline:
            raise AssertionError(f"state stayed {body['state']!r}, wanted {states}")
        await asyncio.sleep(0.05)


# /api/delete


async def test_delete(make_client, fake: Fake) -> None:
    fake.write_config()
    fake.script(delete=response("delete_ok"))
    client = await make_client()
    resp = await client.post(
        "/api/delete", json={"ids": [5, 7, 5], "frame": "frame1"}, headers=AUTH
    )
    assert resp.status == 200
    assert await resp.json() == {"requested": 2, "frame": "frame1"}
    (call,) = fake.calls()
    # Duplicates are dropped, not refused, and order is kept.
    assert call["args"] == ["5", "7"]
    assert call["flags"]["-frame"] == "frame1"


async def test_delete_default_frame(make_client, fake: Fake) -> None:
    fake.write_config()
    fake.script(delete=response("delete_ok", stdout="Removed 1 item(s) from frame1.\n"))
    client = await make_client()
    resp = await client.post("/api/delete", json={"ids": [MAX_ID]}, headers=AUTH)
    assert resp.status == 200
    assert (await resp.json())["frame"] == "frame1"
    assert "-frame" not in fake.calls()[0]["flags"]


async def test_delete_from_ingress(make_client, fake: Fake) -> None:
    fake.write_config()
    fake.script(delete=response("delete_ok"))
    client = await make_client(ingress=True)
    resp = await client.post("/api/delete", json={"ids": [1]})
    assert resp.status == 200


@pytest.mark.parametrize(
    "body",
    [
        {},
        {"ids": []},
        {"ids": list(range(1, 102))},
        {"ids": [0]},
        {"ids": [MIN_ID - 1]},
        {"ids": [MAX_ID + 1]},
        {"ids": [True]},
        {"ids": [1.0]},
        {"ids": [1.5]},
        {"ids": ["12a"]},
        {"ids": [None]},
        {"ids": 12},
        {"ids": "12"},
        {"ids": [1], "frame": ""},
        {"ids": [1], "frame": 3},
    ],
    ids=[
        "missing",
        "empty",
        "over-100",
        "zero",
        "under-int64",
        "over-int64",
        "bool",
        "float-whole",
        "float",
        "string",
        "null",
        "bare-int",
        "bare-string",
        "blank-frame",
        "frame-not-string",
    ],
)
async def test_delete_validates(make_client, fake: Fake, body: Any) -> None:
    fake.write_config()
    client = await make_client()
    resp = await client.post("/api/delete", json=body, headers=AUTH)
    assert resp.status == 400
    assert (await resp.json())["code"] == "bad_request"
    assert fake.calls() == []


async def test_delete_accepts_negative_ids(make_client, fake: Fake) -> None:
    fake.write_config()
    fake.script(delete=response("delete_ok"))
    client = await make_client()
    resp = await client.post(
        "/api/delete", json={"ids": [-5, MIN_ID, MAX_ID]}, headers=AUTH
    )
    assert resp.status == 200
    assert (await resp.json())["requested"] == 3
    assert fake.calls()[-1]["args"] == ["-5", str(MIN_ID), str(MAX_ID)]


async def test_delete_accepts_100(make_client, fake: Fake) -> None:
    fake.write_config()
    fake.script(delete=response("delete_ok"))
    client = await make_client()
    resp = await client.post(
        "/api/delete", json={"ids": list(range(1, 101))}, headers=AUTH
    )
    assert resp.status == 200
    assert (await resp.json())["requested"] == 100


@pytest.mark.parametrize(
    ("fixture", "status", "code"),
    [
        ("delete_missing_permission", 403, "missing_permission"),
        ("delete_declined", 403, "declined"),
        ("delete_missing_photo", 404, "missing_photo"),
        ("delete_ack_timeout", 504, "timeout"),
    ],
)
async def test_delete_errors(
    make_client, fake: Fake, fixture: str, status: int, code: str
) -> None:
    fake.write_config()
    fake.script(delete=response(fixture))
    client = await make_client()
    resp = await client.post("/api/delete", json={"ids": [1]}, headers=AUTH)
    assert resp.status == status
    body = await resp.json()
    assert body["code"] == code
    assert "unframeo permission" not in body["error"]


# /api/permission


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("POST", "/api/permission"),
        ("GET", "/api/permission"),
        ("POST", "/api/permission/cancel"),
    ],
)
async def test_permission_is_ingress_only(
    make_client, fake: Fake, method: str, path: str
) -> None:
    fake.write_config()
    client = await make_client()
    resp = await client.request(method, path, headers=AUTH, json={})
    assert resp.status == 403
    assert (await resp.json())["code"] == "ingress_only"
    assert fake.calls() == []


async def test_permission_idle(make_client, fake: Fake) -> None:
    fake.write_config()
    client = await make_client(ingress=True)
    body = await (await client.get("/api/permission")).json()
    assert body["state"] == "idle"


async def test_permission_moves_through_asked_to_granted(
    make_client, fake: Fake
) -> None:
    fake.write_config()
    fake.script(permission=response("permission_granted", sleep=0.5))
    client = await make_client(ingress=True)
    resp = await client.post("/api/permission", json={"frame": "frame1"})
    assert resp.status == 202
    assert (await resp.json())["state"] in ("connecting", "asked")
    asked = await _wait_state(client, "asked", "granted")
    assert asked["state"] == "asked"
    assert asked["frame"] == "frame1"
    done = await _wait_state(client, "granted")
    assert done["frame"] == "frame1"
    (call,) = fake.calls()
    assert call["command"] == "permission"
    assert call["args"] == ["manage"]


async def test_permission_already(make_client, fake: Fake) -> None:
    fake.write_config()
    fake.script(permission=response("permission_already"))
    client = await make_client(ingress=True)
    await client.post("/api/permission", json={})
    body = await _wait_state(client, "already")
    assert body["frame"] == "frame1"


@pytest.mark.parametrize(
    ("fixture", "state"),
    [
        ("permission_not_approved", "not_approved"),
        ("permission_denied_declined", "declined"),
        ("permission_denied_missing_permission", "declined"),
        ("permission_denied_unauthorized", "declined"),
        ("unknown_failure", "failed"),
    ],
)
async def test_permission_outcomes(
    make_client, fake: Fake, fixture: str, state: str
) -> None:
    fake.write_config()
    fake.script(permission=response(fixture))
    client = await make_client(ingress=True)
    await client.post("/api/permission", json={})
    body = await _wait_state(client, state)
    assert body["message"]


async def test_permission_one_at_a_time(make_client, fake: Fake) -> None:
    fake.write_config()
    fake.script(permission=response("permission_granted", sleep=2))
    client = await make_client(ingress=True)
    await client.post("/api/permission", json={})
    await _wait_state(client, "asked")
    resp = await client.post("/api/permission", json={})
    assert resp.status == 409
    assert (await resp.json())["state"] == "asked"
    assert len(fake.calls()) == 1


async def test_permission_two_posts_at_once_start_one_request(
    make_client, fake: Fake, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Review 2026-12-13: a double-click must not start two requests. Reading
    the body can yield to the other request, so the test makes it yield."""
    real_json = server._json

    async def slow_json(request: Any) -> Any:
        await asyncio.sleep(0.05)
        return await real_json(request)

    monkeypatch.setattr(server, "_json", slow_json)
    fake.write_config()
    fake.script(permission=response("permission_granted", sleep=2))
    client = await make_client(ingress=True)
    first, second = await asyncio.gather(
        client.post("/api/permission", json={}),
        client.post("/api/permission", json={}),
    )
    assert sorted([first.status, second.status]) == [202, 409]
    await _wait_state(client, "asked")
    await asyncio.sleep(0.3)
    assert len(fake.calls()) == 1


async def test_permission_holds_the_lock(make_client, fake: Fake) -> None:
    fake.write_config()
    fake.script(permission=response("permission_granted", sleep=2))
    client = await make_client(ingress=True)
    await client.post("/api/permission", json={})
    await _wait_state(client, "asked")
    status = await (await client.get("/api/status")).json()
    assert status["busy"] is True


async def test_permission_cancel(make_client, fake: Fake) -> None:
    fake.write_config()
    fake.script(
        permission=response("permission_granted", sleep=30),
        delete=response("delete_ok"),
    )
    client = await make_client(
        ingress=True, unframeo=fake.unframeo(timeouts=fast(permission=60))
    )
    await client.post("/api/permission", json={})
    await _wait_state(client, "asked")
    pid = fake.calls()[0]["pid"]
    resp = await client.post("/api/permission/cancel", json={})
    assert resp.status == 200
    body = await _wait_state(client, "cancelled")
    assert body["state"] == "cancelled"
    assert not _alive(pid)
    # The lock is free again: a delete runs straight away.
    resp = await client.post("/api/delete", json={"ids": [1]})
    assert resp.status == 200


async def test_permission_cancel_when_idle(make_client, fake: Fake) -> None:
    fake.write_config()
    client = await make_client(ingress=True)
    resp = await client.post("/api/permission/cancel", json={})
    assert resp.status == 200
    assert (await resp.json())["state"] == "idle"


async def test_app_cleanup_stops_a_running_request(make_client, fake: Fake) -> None:
    fake.write_config()
    fake.script(permission=response("permission_granted", sleep=30))
    client = await make_client(
        ingress=True, unframeo=fake.unframeo(timeouts=fast(permission=60))
    )
    await client.post("/api/permission", json={})
    await _wait_state(client, "asked")
    pid = fake.calls()[0]["pid"]
    await client.close()  # runs the app's on_cleanup
    assert not _alive(pid)


# Permission cache in /api/status


async def _may_manage(client: TestClient) -> Any:
    status = await (await client.get("/api/status", headers=AUTH)).json()
    (frame,) = status["frames"]
    return frame["may_manage"]


async def test_cache_unknown_until_learnt(make_client, fake: Fake) -> None:
    fake.write_config()
    client = await make_client()
    assert await _may_manage(client) is None
    assert fake.calls() == []


@pytest.mark.parametrize(
    ("view", "manage", "expected"),
    [(True, True, True), (False, True, False), (True, False, False)],
)
async def test_cache_from_info_needs_view_and_manage(
    make_client, fake: Fake, view: bool, manage: bool, expected: bool
) -> None:
    fake.write_config()
    fake.script(info={"exit": 0, "stdout": _info_out(view=view, manage=manage)})
    client = await make_client()
    assert (await client.get("/api/info", headers=AUTH)).status == 200
    assert await _may_manage(client) is expected


async def test_cache_from_permission(make_client, fake: Fake) -> None:
    fake.write_config()
    fake.script(permission=response("permission_already"))
    client = await make_client(ingress=True)
    await client.post("/api/permission", json={})
    await _wait_state(client, "already")
    assert await _may_manage(client) is True


async def test_cache_from_delete(make_client, fake: Fake) -> None:
    fake.write_config()
    fake.script(delete=response("delete_missing_permission"))
    client = await make_client()
    await client.post("/api/delete", json={"ids": [1]}, headers=AUTH)
    assert await _may_manage(client) is False
    fake.script(delete=response("delete_ok"))
    await client.post("/api/delete", json={"ids": [1]}, headers=AUTH)
    assert await _may_manage(client) is True


async def test_cache_is_per_frame(make_client, fake: Fake) -> None:
    config = dict(CONFIG_ONE_FRAME)
    config["frames"] = {
        **CONFIG_ONE_FRAME["frames"],
        "hall": {"peer_id": "fedcba9876543210", "name": "hall"},
    }
    fake.write_config(config)
    fake.script(delete=response("delete_ok", stdout="Removed 1 item(s) from hall.\n"))
    client = await make_client()
    await client.post("/api/delete", json={"ids": [1], "frame": "hall"}, headers=AUTH)
    status = await (await client.get("/api/status", headers=AUTH)).json()
    by_name = {f["name"]: f["may_manage"] for f in status["frames"]}
    assert by_name == {"frame1": None, "hall": True}
