"""Tests for app start-up: state, options, client name and discovery."""

from __future__ import annotations

import json
import logging
from pathlib import Path
import stat
from typing import Any

from aiohttp import ClientSession, web
from conftest import CONFIG_ONE_FRAME, Fake, response
import pytest

from unframeo_app.__main__ import (
    DEFAULT_OPTIONS,
    announce,
    apply_client_name,
    load_options,
    load_state,
)


def test_state_created_once(tmp_path: Path) -> None:
    first = load_state(tmp_path)
    assert len(first.token) >= 32
    assert len(first.instance_id) == 32
    assert stat.S_IMODE((tmp_path / "api_token").stat().st_mode) == 0o600
    second = load_state(tmp_path)
    assert second == first


def test_state_tokens_differ_between_installs(tmp_path: Path) -> None:
    a = load_state(tmp_path / "a")
    b = load_state(tmp_path / "b")
    assert a.token != b.token
    assert a.instance_id != b.instance_id


def test_state_rewrites_empty_files(tmp_path: Path) -> None:
    (tmp_path / "api_token").write_text("\n")
    (tmp_path / "instance_id").write_text("")
    state = load_state(tmp_path)
    assert state.token
    assert state.instance_id


def test_options_defaults(tmp_path: Path) -> None:
    assert load_options(tmp_path / "missing.json") == DEFAULT_OPTIONS
    assert DEFAULT_OPTIONS == {
        "client_name": "Home Assistant",
        "network": "auto",
        "discover_seconds": 2,
        "log_level": "info",
    }


def test_options_from_file(tmp_path: Path) -> None:
    path = tmp_path / "options.json"
    path.write_text(json.dumps({"client_name": "Hall", "network": "local"}))
    options = load_options(path)
    assert options["client_name"] == "Hall"
    assert options["network"] == "local"
    assert options["discover_seconds"] == 2


async def test_client_name_applied_when_different(fake: Fake) -> None:
    fake.write_config(dict(CONFIG_ONE_FRAME, client_name="root@unframeo"))
    fake.script(name=response("name_ok"))
    await apply_client_name(fake.unframeo(), "Home Assistant")
    (call,) = fake.calls()
    assert call["args"] == ["Home Assistant"]


async def test_client_name_left_alone_when_same(fake: Fake) -> None:
    fake.write_config()
    await apply_client_name(fake.unframeo(), "Home Assistant")
    assert fake.calls() == []


async def test_client_name_skipped_before_pairing(fake: Fake) -> None:
    await apply_client_name(fake.unframeo(), "Home Assistant")
    assert fake.calls() == []


async def test_client_name_failure_does_not_stop_start(
    fake: Fake, caplog: pytest.LogCaptureFixture
) -> None:
    fake.write_config(dict(CONFIG_ONE_FRAME, client_name="old"))
    fake.script(name={"exit": 1, "stderr": "unframeo: config: disk full\n"})
    await apply_client_name(fake.unframeo(), "Home Assistant")
    assert "disk full" in caplog.text


async def _supervisor(aiohttp_server: Any, status: int = 200):
    seen: list[dict[str, Any]] = []

    async def discovery(request: web.Request) -> web.Response:
        seen.append(
            {
                "auth": request.headers.get("Authorization"),
                "body": await request.json(),
            }
        )
        return web.json_response({"result": "ok", "data": {}}, status=status)

    app = web.Application()
    app.router.add_post("/discovery", discovery)
    server = await aiohttp_server(app)
    return server, seen


async def test_announce(aiohttp_server: Any) -> None:
    server, seen = await _supervisor(aiohttp_server)
    async with ClientSession() as session:
        ok = await announce(
            session,
            str(server.make_url("")),
            "supervisor-token",
            token="api-token",
            instance_id="abc",
        )
    assert ok
    assert seen == [
        {
            "auth": "Bearer supervisor-token",
            "body": {
                "service": "unframeo",
                "config": {
                    "host": "127.0.0.1",
                    "port": 8766,
                    "token": "api-token",
                    "instance_id": "abc",
                },
            },
        }
    ]


async def test_announce_failure_is_logged(
    aiohttp_server: Any, caplog: pytest.LogCaptureFixture
) -> None:
    server, _ = await _supervisor(aiohttp_server, status=400)
    async with ClientSession() as session:
        ok = await announce(
            session, str(server.make_url("")), "t", token="x", instance_id="y"
        )
    assert not ok
    assert "discovery" in caplog.text.lower()
    assert "x" not in [r.getMessage() for r in caplog.records]


async def test_announce_unreachable(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.WARNING)
    async with ClientSession() as session:
        ok = await announce(
            session, "http://127.0.0.1:9", "t", token="x", instance_id="y"
        )
    assert not ok


async def test_announce_without_supervisor_token() -> None:
    async with ClientSession() as session:
        ok = await announce(
            session, "http://127.0.0.1:9", None, token="x", instance_id="y"
        )
    assert not ok
