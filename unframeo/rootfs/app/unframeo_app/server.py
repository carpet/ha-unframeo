"""The app's HTTP API, used by the integration and the Ingress page."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
import contextlib
from dataclasses import dataclass, field
from datetime import UTC, datetime
import hmac
import logging
import os
from pathlib import Path
import shutil
import tempfile
from typing import Any

from aiohttp import BodyPartReader, web

from .cli import ID_TEXT, MAX_ID, MIN_ID, Unframeo, UnframeoError
from .previews import PreviewCache

_LOGGER = logging.getLogger(__name__)

MAX_UPLOAD = 64 * 1024 * 1024
MAX_FIELD = 4096
# 9999-12-31T23:59:59.999Z: later values overflow time_t on some platforms.
MAX_TAKEN_MS = 253_402_300_799_999
RETRY_AFTER = 5
MAX_DELETE = 100
MAX_PREVIEWS = 20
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
    "missing_permission": 403,
    "declined": 403,
    "missing_photo": 404,
    "not_paired": 409,
    "name_taken": 409,
    "unpaired_on_frame": 409,
    "too_large": 413,
    "busy": 503,
    "timeout": 504,
    "unreachable": 504,
    "not_approved": 504,
}

# Permission request states that are still running.
RUNNING = ("connecting", "asked")


@dataclass
class Permission:
    """The one permission request the page can run at a time."""

    frame: str | None = None
    state: str = "idle"
    message: str = ""
    task: asyncio.Task[None] | None = None

    def as_dict(self) -> dict[str, Any]:
        return {"frame": self.frame, "state": self.state, "message": self.message}


@dataclass
class ManageCache:
    """Whether each frame lets this client manage photos, by frame name.
    In memory only: the integration's hourly info poll refills it.
    page_changed: when the page last deleted, hid or showed photos (ISO, UTC),
    so the integration knows to count them again."""

    by_frame: dict[str, bool] = field(default_factory=dict)
    page_changed: str | None = None


UNFRAMEO: web.AppKey[Unframeo] = web.AppKey("unframeo", Unframeo)
SETTINGS: web.AppKey[dict[str, Any]] = web.AppKey("settings", dict)
PERMISSION: web.AppKey[Permission] = web.AppKey("permission", Permission)
MANAGE: web.AppKey[ManageCache] = web.AppKey("manage", ManageCache)
PREVIEWS: web.AppKey[PreviewCache] = web.AppKey("previews", PreviewCache)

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
    if request.path == "/api/instance":
        return await handler(request)  # says only which install this is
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


def _frame_name(unframeo: Unframeo, frame: str | None) -> str | None:
    """The frame a command goes to: the one named, else the default, else the
    only one paired."""
    if frame:
        return frame
    config = unframeo.read_config()
    if config["default_frame"]:
        return config["default_frame"]
    frames = config["frames"]
    return frames[0]["name"] if len(frames) == 1 else None


def _id(value: Any) -> int:
    """A photo id: an integer, or a decimal string of one, since ids can
    exceed what a JavaScript number holds."""
    # bool is an int subclass, and 1.0 is not an id either.
    if isinstance(value, str) and ID_TEXT.match(value):
        value = int(value)
    if type(value) is not int or value == 0 or not MIN_ID <= value <= MAX_ID:
        raise ApiError("bad_request", "each id must be a non-zero 64-bit integer")
    return value


def _ids(body: dict[str, Any], limit: int = MAX_DELETE) -> list[int]:
    ids = body.get("ids")
    if not isinstance(ids, list) or not ids:
        raise ApiError("bad_request", "ids must be a non-empty list of photo ids")
    if len(ids) > limit:
        raise ApiError("bad_request", f"at most {limit} ids at a time")
    result: list[int] = []
    for value in ids:
        photo_id = _id(value)
        if photo_id not in result:
            result.append(photo_id)
    return result


# Handlers


async def index(request: web.Request) -> web.Response:
    return web.FileResponse(STATIC / "index.html")  # type: ignore[return-value]


async def status(request: web.Request) -> web.Response:
    settings = request.app[SETTINGS]
    unframeo = request.app[UNFRAMEO]
    config = unframeo.read_config()
    manage = request.app[MANAGE].by_frame
    for frame in config["frames"]:
        frame["may_manage"] = manage.get(frame["name"])
    return web.json_response(
        {
            "instance_id": settings["instance_id"],
            "version": settings["version"],
            **config,
            "busy": unframeo.busy,
            "photos_changed": request.app[MANAGE].page_changed,
        }
    )


async def instance(request: web.Request) -> web.Response:
    """The instance id, without a token, so the integration can tell an app
    reinstalled under it (new id) from a token that is simply wrong."""
    return web.json_response({"instance_id": request.app[SETTINGS]["instance_id"]})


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
    # unframeo's Granted needs both, so the cache does too.
    request.app[MANAGE].by_frame[result.frame] = result.may_view and result.may_manage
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
            elif part.name in ("taken", "caption", "fit", "frame", "id"):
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
        photo_id = _id(fields["id"]) if fields.get("id") else None
        if taken is not None:
            os.utime(path, (taken, taken))
        result = await unframeo.send(
            path,
            frame=fields.get("frame") or None,
            caption=fields.get("caption") or None,
            fit=fit,
            photo_id=photo_id,
        )
    finally:
        shutil.rmtree(workdir, ignore_errors=True)
    return web.json_response({"id": result.id, "frame": result.frame})


async def _manage(
    request: web.Request, run: Callable[[list[int], str | None], Awaitable[int]]
) -> web.Response:
    """Delete, hide or show: commands that need the permission to manage
    photos, so their outcome also tells the page whether it is granted."""
    body = await _json(request)
    ids = _ids(body)
    frame = _string(body, "frame", required=False)
    name = _frame_name(request.app[UNFRAMEO], frame)
    manage = request.app[MANAGE]
    cache = manage.by_frame
    try:
        await run(ids, frame)
    except UnframeoError as err:
        if err.code == "missing_permission" and name:
            cache[name] = False
        raise
    finally:
        # The integration lists after its own changes. A failed batch may
        # still have changed some photos.
        if request["ingress"]:
            manage.page_changed = datetime.now(UTC).isoformat()
    if name:
        cache[name] = True
    return web.json_response({"requested": len(ids), "frame": name})


async def delete(request: web.Request) -> web.Response:
    return await _manage(request, request.app[UNFRAMEO].delete)


async def hide(request: web.Request) -> web.Response:
    return await _manage(request, request.app[UNFRAMEO].hide)


async def show(request: web.Request) -> web.Response:
    return await _manage(request, request.app[UNFRAMEO].show)


async def photos(request: web.Request) -> web.Response:
    frame = request.query.get("frame") or None
    unframeo = request.app[UNFRAMEO]
    name = _frame_name(unframeo, frame)
    items = await unframeo.list(frame)
    if name:
        await asyncio.to_thread(
            request.app[PREVIEWS].keep_only, name, {p.id for p in items}
        )
    return web.json_response({"frame": name, "photos": [p.as_dict() for p in items]})


def _preview_frame(unframeo: Unframeo, frame: str | None) -> str:
    name = _frame_name(unframeo, frame)
    if name is None:
        raise ApiError("bad_request", "choose a frame: more than one is paired")
    return name


async def previews(request: web.Request) -> web.Response:
    """Fetch the previews not yet cached, in one unframeo call, and say which
    are available. The page then loads each from /api/photos/{id}/preview."""
    _ingress_only(request)
    body = await _json(request)
    ids = _ids(body, MAX_PREVIEWS)
    frame = _string(body, "frame", required=False)
    unframeo = request.app[UNFRAMEO]
    name = _preview_frame(unframeo, frame)
    cache = request.app[PREVIEWS]
    cached = await asyncio.to_thread(_cached, cache, name, ids)
    wanted = [i for i in ids if i not in cached]
    if wanted:
        workdir = await asyncio.to_thread(_work_dir, cache.root)
        try:
            found = await unframeo.previews(wanted, workdir, frame=name)
            await asyncio.to_thread(_add_all, cache, name, found)
        finally:
            await asyncio.to_thread(shutil.rmtree, workdir, ignore_errors=True)
    available = await asyncio.to_thread(_cached, cache, name, ids)
    return web.json_response(
        {"frame": name, "available": [str(i) for i in ids if i in available]}
    )


def _cached(cache: PreviewCache, name: str, ids: list[int]) -> set[int]:
    return {i for i in ids if cache.get(name, i) is not None}


def _work_dir(root: Path) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    return Path(tempfile.mkdtemp(prefix="get-", dir=root))


def _add_all(cache: PreviewCache, name: str, found: dict[int, Path]) -> None:
    for photo_id, path in found.items():
        cache.add(name, photo_id, path)


async def preview(request: web.Request) -> web.StreamResponse:
    _ingress_only(request)
    photo_id = _id(request.match_info["id"])
    frame = request.query.get("frame") or None
    name = _preview_frame(request.app[UNFRAMEO], frame)
    path = await asyncio.to_thread(request.app[PREVIEWS].get, name, photo_id)
    if path is None:
        raise ApiError("missing_photo", "no preview of that photo is cached")
    return web.FileResponse(path, headers={"Cache-Control": "private, max-age=3600"})


async def _run_permission(app: web.Application, frame: str | None) -> None:
    state = app[PERMISSION]
    unframeo = app[UNFRAMEO]

    def asked() -> None:
        state.state = "asked"
        state.message = "Approve the request on the frame now."

    try:
        outcome = await unframeo.permission_manage(frame=frame, on_asked=asked)
    except asyncio.CancelledError:
        state.state, state.message = "cancelled", "The request was cancelled."
        raise
    except UnframeoError as err:
        code = err.code if err.code in ("declined", "not_approved") else "failed"
        if code == "not_approved":
            # The frame never reports a Deny (step 0), so a timeout may be one.
            message = "The frame denied the request, or nobody answered it in time."
        else:
            message = str(err)
        state.state, state.message = code, message
        return
    except Exception as err:
        _LOGGER.exception("Permission request failed")
        state.state, state.message = "failed", str(err)
        return
    state.state = outcome
    state.message = (
        "The frame already lets Home Assistant delete photos."
        if outcome == "already"
        else "The frame now lets Home Assistant delete photos."
    )
    if state.frame:
        app[MANAGE].by_frame[state.frame] = True


async def permission_start(request: web.Request) -> web.Response:
    _ingress_only(request)
    state = request.app[PERMISSION]
    body = await _json(request) if request.can_read_body else {}
    frame = _string(body, "frame", required=False)
    # Checked after the last await, so two requests at once cannot both pass
    # before either marks the state as running.
    if state.state in RUNNING:
        return web.json_response(
            {**state.as_dict(), "code": "running", "error": "a request is running"},
            status=409,
        )
    unframeo = request.app[UNFRAMEO]
    if not unframeo.read_config()["paired"]:
        raise UnframeoError(
            "not_paired", "no frame is paired yet: pair one from the app's page"
        )
    state.frame = _frame_name(unframeo, frame)
    state.state, state.message = "connecting", "Connecting to the frame."
    state.task = asyncio.create_task(_run_permission(request.app, frame))
    return web.json_response(state.as_dict(), status=202)


async def permission_get(request: web.Request) -> web.Response:
    _ingress_only(request)
    return web.json_response(request.app[PERMISSION].as_dict())


async def _stop_permission(app: web.Application) -> None:
    task = app[PERMISSION].task
    if task and not task.done():
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task


async def permission_cancel(request: web.Request) -> web.Response:
    _ingress_only(request)
    await _stop_permission(request.app)
    return web.json_response(request.app[PERMISSION].as_dict())


def create_app(
    *,
    unframeo: Unframeo,
    token: str,
    instance_id: str,
    version: str,
    client_name: str,
    ingress_ip: str = INGRESS_IP,
    upload_dir: Path | None = None,
    preview_dir: Path | None = None,
    max_upload: int = MAX_UPLOAD,
) -> web.Application:
    app = web.Application(middlewares=[_errors, _auth])
    app[UNFRAMEO] = unframeo
    app[PERMISSION] = Permission()
    app[MANAGE] = ManageCache()
    app[PREVIEWS] = PreviewCache(
        preview_dir or Path(tempfile.gettempdir()) / "unframeo-previews"
    )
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
    app.router.add_get("/api/instance", instance)
    app.router.add_post("/api/pair", pair)
    app.router.add_post("/api/forget", forget)
    app.router.add_post("/api/name", name)
    app.router.add_get("/api/info", info)
    app.router.add_post("/api/send", send)
    app.router.add_post("/api/discover", discover)
    app.router.add_get("/api/token", get_token)
    app.router.add_post("/api/delete", delete)
    app.router.add_post("/api/hide", hide)
    app.router.add_post("/api/show", show)
    app.router.add_get("/api/photos", photos)
    app.router.add_post("/api/previews", previews)
    app.router.add_get("/api/photos/{id}/preview", preview)
    app.router.add_post("/api/permission", permission_start)
    app.router.add_get("/api/permission", permission_get)
    app.router.add_post("/api/permission/cancel", permission_cancel)

    async def stop(app: web.Application) -> None:
        await _stop_permission(app)

    app.on_cleanup.append(stop)
    return app
