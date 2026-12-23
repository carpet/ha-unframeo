"""Fixtures for the integration tests: a fake unframeo app on a real socket."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator
from dataclasses import dataclass, field
from typing import Any

from aiohttp import web
from aiohttp.test_utils import TestServer
from homeassistant.core import HomeAssistant
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.unframeo.const import CONF_TOKEN, CONF_URL, DOMAIN

TOKEN = "synthetic-token-abcdef"
INSTANCE_ID = "0f0e0d0c0b0a09080706050403020100"
PEER_ID = "0123456789abcdef"
PHOTO_ID = 1765190400123

INFO_LOCAL = {
    "frame": "frame1",
    "reached_over": "local",
    "address": "192.168.1.50:41234",
    "name": "Kitchen",
    "placement": None,
    "screen": [1280, 800],
    "may_view": False,
    "may_manage": False,
    "max_video": None,
}


def photo(photo_id: int, *, visible: bool = True, kind: str = "photo") -> dict:
    """One photo as the app's /api/photos gives it."""
    return {
        "id": str(photo_id),
        "kind": kind,
        "taken": "2026-12-08T10:00:00+00:00",
        "received": "2026-12-08T10:40:00+00:00",
        "visible": visible,
    }


def status_body(
    frames: list[str] | None = None,
    *,
    version: str = "0.1.0",
    may_manage: bool | None = None,
) -> dict[str, Any]:
    names = ["frame1"] if frames is None else frames
    return {
        "instance_id": INSTANCE_ID,
        "version": version,
        "paired": bool(names),
        "frames": [
            {
                "name": n,
                "peer_id": PEER_ID if n == "frame1" else f"{n}-peer",
                "paired_at": "2026-12-08T10:00:00Z",
                "may_manage": may_manage,
            }
            for n in names
        ],
        "default_frame": names[0] if names else None,
        "client_name": "Home Assistant",
        "busy": False,
    }


def error(code: str, status: int, retry_after: int | None = None) -> web.Response:
    headers = {"Retry-After": str(retry_after)} if retry_after is not None else None
    return web.json_response(
        {"error": f"synthetic {code}", "code": code}, status=status, headers=headers
    )


@dataclass
class Upload:
    fields: dict[str, str]
    data: bytes
    filename: str | None
    content_type: str | None


@dataclass
class FakeApp:
    """The app's HTTP API, scripted per test."""

    status: dict[str, Any] = field(default_factory=status_body)
    info: dict[str, Any] = field(default_factory=lambda: dict(INFO_LOCAL))
    # Queued responses for the next calls; empty means success.
    info_errors: list[web.Response] = field(default_factory=list)
    # None in the queue lets that send succeed.
    send_errors: list[web.Response | None] = field(default_factory=list)
    uploads: list[Upload] = field(default_factory=list)
    # Each send returns PHOTO_ID, PHOTO_ID + 1, ... in order.
    sent_count: int = 0
    # When set, send requests wait for it before answering.
    send_gate: asyncio.Event | None = None
    # The frame a send without a frame field reports (the app's default).
    send_frame: str = "frame1"
    # Delete: request bodies received, and queued error responses.
    deletes: list[dict[str, Any]] = field(default_factory=list)
    delete_errors: list[web.Response] = field(default_factory=list)
    # When set, delete requests wait for it before answering.
    delete_gate: asyncio.Event | None = None
    info_calls: list[str | None] = field(default_factory=list)
    # When set, info requests wait for it before answering.
    info_gate: asyncio.Event | None = None
    # Photos: what /api/photos lists, queued errors, and the frames asked.
    photos: list[dict[str, Any]] = field(default_factory=list)
    photos_errors: list[web.Response] = field(default_factory=list)
    photos_calls: list[str | None] = field(default_factory=list)
    # Hide and show: request bodies received, and queued error responses.
    hides: list[dict[str, Any]] = field(default_factory=list)
    shows: list[dict[str, Any]] = field(default_factory=list)
    visibility_errors: list[web.Response] = field(default_factory=list)
    # /api/instance: the id it reports, or None for an app without it (404).
    instance_id: str | None = INSTANCE_ID
    # The order send, delete and photos requests arrived in.
    events: list[str] = field(default_factory=list)
    # Extra routes for URL sending, path -> handler.
    files: dict[str, Any] = field(default_factory=dict)
    server: TestServer | None = None

    @property
    def url(self) -> str:
        assert self.server is not None
        return str(self.server.make_url("")).rstrip("/")

    def _authorised(self, request: web.Request) -> bool:
        return request.headers.get("Authorization") == f"Bearer {TOKEN}"

    async def handle_status(self, request: web.Request) -> web.Response:
        if not self._authorised(request):
            return error("unauthorised", 401)
        return web.json_response(self.status)

    async def handle_info(self, request: web.Request) -> web.Response:
        if not self._authorised(request):
            return error("unauthorised", 401)
        self.info_calls.append(request.query.get("frame"))
        if self.info_gate is not None:
            await self.info_gate.wait()
        if self.info_errors:
            return self.info_errors.pop(0)
        return web.json_response(self.info)

    async def handle_send(self, request: web.Request) -> web.Response:
        if not self._authorised(request):
            return error("unauthorised", 401)
        fields: dict[str, str] = {}
        data = b""
        filename = content_type = None
        reader = await request.multipart()
        while (part := await reader.next()) is not None:
            if part.name == "file":
                data = await part.read()
                filename = part.filename
                content_type = part.headers.get("Content-Type")
            else:
                fields[part.name or ""] = (await part.read()).decode()
        self.uploads.append(Upload(fields, data, filename, content_type))
        self.events.append("send")
        if self.send_gate is not None:
            await self.send_gate.wait()
        if self.send_errors and (queued := self.send_errors.pop(0)) is not None:
            return queued
        # A chosen id is used as given, as unframeo's -id does.
        photo_id = int(fields["id"]) if "id" in fields else PHOTO_ID + self.sent_count
        self.sent_count += 1
        return web.json_response(
            {"id": photo_id, "frame": fields.get("frame") or self.send_frame}
        )

    async def handle_delete(self, request: web.Request) -> web.Response:
        if not self._authorised(request):
            return error("unauthorised", 401)
        body = await request.json()
        self.deletes.append(body)
        self.events.append("delete")
        if self.delete_gate is not None:
            await self.delete_gate.wait()
        if self.delete_errors:
            return self.delete_errors.pop(0)
        return web.json_response(
            {"requested": len(body["ids"]), "frame": body.get("frame") or "frame1"}
        )

    async def handle_photos(self, request: web.Request) -> web.Response:
        if not self._authorised(request):
            return error("unauthorised", 401)
        self.photos_calls.append(request.query.get("frame"))
        self.events.append("photos")
        if self.photos_errors:
            return self.photos_errors.pop(0)
        return web.json_response(
            {"frame": request.query.get("frame") or "frame1", "photos": self.photos}
        )

    async def _visibility(
        self, request: web.Request, bodies: list[dict[str, Any]]
    ) -> web.Response:
        if not self._authorised(request):
            return error("unauthorised", 401)
        body = await request.json()
        bodies.append(body)
        if self.visibility_errors:
            return self.visibility_errors.pop(0)
        return web.json_response(
            {"requested": len(body["ids"]), "frame": body.get("frame") or "frame1"}
        )

    async def handle_hide(self, request: web.Request) -> web.Response:
        return await self._visibility(request, self.hides)

    async def handle_show(self, request: web.Request) -> web.Response:
        return await self._visibility(request, self.shows)

    async def handle_instance(self, request: web.Request) -> web.Response:
        if self.instance_id is None:
            return web.Response(status=404, text="404: Not Found")
        return web.json_response({"instance_id": self.instance_id})

    def deleted_ids(self) -> list[int]:
        """Every id asked for, in order, across all delete calls."""
        return [i for body in self.deletes for i in body["ids"]]

    async def handle_file(self, request: web.Request) -> web.StreamResponse:
        return await self.files[request.match_info["name"]](request)

    def app(self) -> web.Application:
        app = web.Application()
        app.router.add_get("/api/status", self.handle_status)
        app.router.add_get("/api/info", self.handle_info)
        app.router.add_post("/api/send", self.handle_send)
        app.router.add_post("/api/delete", self.handle_delete)
        app.router.add_get("/api/photos", self.handle_photos)
        app.router.add_post("/api/hide", self.handle_hide)
        app.router.add_post("/api/show", self.handle_show)
        app.router.add_get("/api/instance", self.handle_instance)
        app.router.add_get("/files/{name}", self.handle_file)
        return app


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(enable_custom_integrations: None) -> None:
    """Load custom_components/unframeo in every test."""


@pytest.fixture
async def fake_app(socket_enabled: None) -> AsyncGenerator[FakeApp]:
    fake = FakeApp()
    server = TestServer(fake.app(), host="127.0.0.1")
    await server.start_server()
    fake.server = server
    yield fake
    await server.close()


@pytest.fixture
def entry(fake_app: FakeApp) -> MockConfigEntry:
    return MockConfigEntry(
        domain=DOMAIN,
        title="Frameo",
        unique_id=INSTANCE_ID,
        data={CONF_URL: fake_app.url, CONF_TOKEN: TOKEN},
    )


@pytest.fixture
async def setup(hass: HomeAssistant, entry: MockConfigEntry) -> MockConfigEntry:
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    return entry
