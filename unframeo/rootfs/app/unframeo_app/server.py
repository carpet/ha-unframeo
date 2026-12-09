"""The app's HTTP API, used by the integration and the Ingress page."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
import hmac
import logging
import os
from pathlib import Path
import shutil
import tempfile
from typing import Any

from aiohttp import BodyPartReader, web

from .cli import Unframeo, UnframeoError

_LOGGER = logging.getLogger(__name__)

MAX_UPLOAD = 64 * 1024 * 1024
MAX_FIELD = 4096
# 9999-12-31T23:59:59.999Z: later values overflow time_t on some platforms.
MAX_TAKEN_MS = 253_402_300_799_999
RETRY_AFTER = 5
INGRESS_IP = "172.30.32.2"
STATIC = Path(__file__).parent / "static"

# The same table unframeo uses for URLs (download.go), so an upload is filed
# on the frame under the same extension a URL with that type would be.
PHOTO_TYPES = {
    "image/jpeg": "jpg",
    "image/png": "png",
    "image/gif": "gif",
    "image/webp": "webp",
    "image/heic": "heic",
    "image/heif": "heif",
    "image/bmp": "bmp",
}
PHOTO_EXTENSIONS = {*PHOTO_TYPES.values(), "jpeg"}

STATUS_FOR_CODE = {
    "bad_request": 400,
    "bad_code": 400,
    "unauthorised": 401,
    "not_authorised": 403,
    "ingress_only": 403,
    "not_paired": 409,
    "name_taken": 409,
    "unpaired_on_frame": 409,
    "too_large": 413,
    "busy": 503,
    "timeout": 504,
    "unreachable": 504,
}

UNFRAMEO: web.AppKey[Unframeo] = web.AppKey("unframeo", Unframeo)
SETTINGS: web.AppKey[dict[str, Any]] = web.AppKey("settings", dict)

Handler = Callable[[web.Request], Awaitable[web.StreamResponse]]


class ApiError(Exception):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


def _error(code: str, message: str) -> web.Response:
    status = STATUS_FOR_CODE.get(code, 502)
    headers = {"Retry-After": str(RETRY_AFTER)} if code == "busy" else None
    return web.json_response(
        {"error": message, "code": code}, status=status, headers=headers
    )


@web.middleware
async def _errors(request: web.Request, handler: Handler) -> web.StreamResponse:
    try:
        return await handler(request)
    except (UnframeoError, ApiError) as err:
        return _error(err.code, str(err))


@web.middleware
async def _auth(request: web.Request, handler: Handler) -> web.StreamResponse:
    settings = request.app[SETTINGS]
    if request.remote == settings["ingress_ip"]:
        request["ingress"] = True
        return await handler(request)
    request["ingress"] = False
    header = request.headers.get("Authorization", "")
    scheme, _, supplied = header.partition(" ")
    if scheme != "Bearer" or not hmac.compare_digest(
        supplied.encode(), settings["token"].encode()
    ):
        return _error("unauthorised", "a valid API token is required")
    return await handler(request)


def _ingress_only(request: web.Request) -> None:
    if not request["ingress"]:
        raise ApiError("ingress_only", "only available from the app's own page")


async def _json(request: web.Request) -> dict[str, Any]:
    try:
        body = await request.json()
    except ValueError:
        raise ApiError("bad_request", "the body is not valid JSON") from None
    if not isinstance(body, dict):
        raise ApiError("bad_request", "the body must be a JSON object")
    return body


def _string(body: dict[str, Any], key: str, *, required: bool = True) -> str | None:
    value = body.get(key)
    if value is None and not required:
        return None
    if not isinstance(value, str) or not value.strip():
        raise ApiError("bad_request", f"{key} must be a non-empty string")
    return value.strip()


# Handlers


async def index(request: web.Request) -> web.Response:
    return web.FileResponse(STATIC / "index.html")  # type: ignore[return-value]


async def status(request: web.Request) -> web.Response:
    settings = request.app[SETTINGS]
    unframeo = request.app[UNFRAMEO]
    return web.json_response(
        {
            "instance_id": settings["instance_id"],
            "version": settings["version"],
            **unframeo.read_config(),
            "busy": unframeo.busy,
        }
    )


async def pair(request: web.Request) -> web.Response:
    body = await _json(request)
    code = _string(body, "code")
    name = _string(body, "name", required=False)
    unframeo = request.app[UNFRAMEO]
    assert code is not None
    # unframeo files a pairing under the name given, replacing any other frame
    # already saved under it.
    if name is not None and any(
        f["name"] == name for f in unframeo.read_config()["frames"]
    ):
        raise ApiError(
            "name_taken",
            f"a frame named {name} is already paired: forget it first, "
            "or choose another name",
        )
    frame = await unframeo.pair(code, name=name)
    result: dict[str, Any] = {"frame": frame}
    # The pairing is saved by now, so a failed rename must not report it as
    # failed: the code has been used and cannot be tried again.
    client_name = request.app[SETTINGS]["client_name"].strip()
    if client_name:
        try:
            await unframeo.set_name(client_name)
        except UnframeoError as err:
            _LOGGER.warning("Paired, but could not set the sender name: %s", err)
            result["warning"] = f"paired, but the sender name was not set: {err}"
    return web.json_response(result)


async def forget(request: web.Request) -> web.Response:
    body = await _json(request)
    frame = _string(body, "frame")
    assert frame is not None
    await request.app[UNFRAMEO].forget(frame)
    return web.json_response(
        {
            "forgotten": frame,
            "note": "The frame still lists this client: remove it on the frame too.",
        }
    )


async def name(request: web.Request) -> web.Response:
    body = await _json(request)
    new_name = _string(body, "name")
    assert new_name is not None
    await request.app[UNFRAMEO].set_name(new_name)
    return web.json_response({"client_name": new_name})


async def info(request: web.Request) -> web.Response:
    frame = request.query.get("frame") or None
    result = await request.app[UNFRAMEO].info(frame, poll=True)
    return web.json_response(result.as_dict())


async def discover(request: web.Request) -> web.Response:
    _ingress_only(request)
    output = await request.app[UNFRAMEO].discover()
    return web.json_response({"output": output})


async def get_token(request: web.Request) -> web.Response:
    _ingress_only(request)
    return web.json_response({"token": request.app[SETTINGS]["token"]})


def _extension(filename: str | None, content_type: str | None) -> str:
    if filename:
        ext = Path(filename).suffix.lower().lstrip(".")
        if ext in PHOTO_EXTENSIONS:
            return "jpg" if ext == "jpeg" else ext
    if content_type:
        mt = content_type.split(";", 1)[0].strip().lower()
        if mt in PHOTO_TYPES:
            return PHOTO_TYPES[mt]
    # unframeo's own fallback (media.go fileExtension).
    return "jpg"


def _taken(value: str | None) -> float | None:
    if value is None or value == "":
        return None
    try:
        ms = int(value)
    except ValueError:
        raise ApiError("bad_request", "taken must be epoch milliseconds") from None
    if ms < 0:
        raise ApiError("bad_request", "taken must not be negative")
    if ms > MAX_TAKEN_MS:
        raise ApiError("bad_request", "taken is too far in the future")
    return ms / 1000


def _fit(value: str | None) -> bool:
    if value is None or value == "":
        return False
    lowered = value.lower()
    if lowered in ("true", "1", "on", "yes"):
        return True
    if lowered in ("false", "0", "off", "no"):
        return False
    raise ApiError("bad_request", "fit must be true or false")


async def send(request: web.Request) -> web.Response:
    unframeo = request.app[UNFRAMEO]
    settings = request.app[SETTINGS]
    if not unframeo.read_config()["paired"]:
        raise UnframeoError(
            "not_paired", "no frame is paired yet: pair one from the app's page"
        )
    if not request.content_type.startswith("multipart/"):
        raise ApiError("bad_request", "send a multipart/form-data upload")

    upload_dir = Path(settings["upload_dir"])
    upload_dir.mkdir(parents=True, exist_ok=True)
    workdir = Path(tempfile.mkdtemp(prefix="send-", dir=upload_dir))
    try:
        fields: dict[str, str] = {}
        path: Path | None = None
        size = 0
        try:
            reader = await request.multipart()
        except ValueError as err:
            raise ApiError("bad_request", f"malformed upload: {err}") from None
        while (part := await reader.next()) is not None:
            if not isinstance(part, BodyPartReader):
                raise ApiError("bad_request", "nested multipart is not supported")
            if part.name == "file":
                if path is not None:
                    raise ApiError("bad_request", "send one file per request")
                ext = _extension(part.filename, part.headers.get("Content-Type"))
                path = workdir / f"photo.{ext}"
                with path.open("wb") as out:
                    while chunk := await part.read_chunk(256 * 1024):
                        size += len(chunk)
                        if size > settings["max_upload"]:
                            raise ApiError(
                                "too_large",
                                f"the upload is over {settings['max_upload']} bytes",
                            )
                        out.write(chunk)
            elif part.name in ("taken", "caption", "fit", "frame"):
                # aiohttp stops reading a part at client_max_size (1 MiB) and
                # answers 413, so a huge field cannot exhaust memory.
                raw = await part.read(decode=True)
                if len(raw) > MAX_FIELD:
                    raise ApiError("bad_request", f"{part.name} is too long")
                fields[part.name] = raw.decode(errors="replace")
            else:
                await part.release()

        if path is None:
            raise ApiError("bad_request", "no file field in the upload")
        if size == 0:
            raise ApiError("bad_request", "the file is empty")
        taken = _taken(fields.get("taken"))
        fit = _fit(fields.get("fit"))
        if taken is not None:
            os.utime(path, (taken, taken))
        result = await unframeo.send(
            path,
            frame=fields.get("frame") or None,
            caption=fields.get("caption") or None,
            fit=fit,
        )
    finally:
        shutil.rmtree(workdir, ignore_errors=True)
    return web.json_response({"id": result.id, "frame": result.frame})


def create_app(
    *,
    unframeo: Unframeo,
    token: str,
    instance_id: str,
    version: str,
    client_name: str,
    ingress_ip: str = INGRESS_IP,
    upload_dir: Path | None = None,
    max_upload: int = MAX_UPLOAD,
) -> web.Application:
    app = web.Application(middlewares=[_errors, _auth])
    app[UNFRAMEO] = unframeo
    app[SETTINGS] = {
        "token": token,
        "instance_id": instance_id,
        "version": version,
        "client_name": client_name,
        "ingress_ip": ingress_ip,
        "upload_dir": upload_dir or Path(tempfile.gettempdir()) / "unframeo-upload",
        "max_upload": max_upload,
    }
    app.router.add_get("/", index)
    app.router.add_get("/api/status", status)
    app.router.add_post("/api/pair", pair)
    app.router.add_post("/api/forget", forget)
    app.router.add_post("/api/name", name)
    app.router.add_get("/api/info", info)
    app.router.add_post("/api/send", send)
    app.router.add_post("/api/discover", discover)
    app.router.add_get("/api/token", get_token)
    return app
