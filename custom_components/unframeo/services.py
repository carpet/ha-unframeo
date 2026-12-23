"""The unframeo actions: send, delete, list_photos, hide, show, delete_sent."""

from __future__ import annotations

from datetime import timedelta
from email.utils import parsedate_to_datetime
import logging
import mimetypes
from pathlib import Path, PurePosixPath
import secrets
from typing import Any
from urllib.parse import urlparse

from aiohttp import ClientError, ClientTimeout
from homeassistant.components import camera
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import (
    HomeAssistant,
    ServiceCall,
    ServiceResponse,
    SupportsResponse,
    callback,
)
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import config_validation as cv, device_registry as dr
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.util import dt as dt_util
import voluptuous as vol
from yarl import URL

from .api import UnframeoApiError
from .const import (
    ATTR_CAMERA,
    ATTR_CAPTION,
    ATTR_FILE,
    ATTR_FIT,
    ATTR_FRAME,
    ATTR_IDS,
    ATTR_OLDER_THAN,
    ATTR_REPLACE,
    ATTR_SLOT,
    ATTR_SOURCE,
    ATTR_URL,
    DOMAIN,
    MIN_DELETE_VERSION,
    MIN_PHOTOS_VERSION,
    SERVICE_DELETE,
    SERVICE_DELETE_SENT,
    SERVICE_HIDE,
    SERVICE_LIST_PHOTOS,
    SERVICE_SEND,
    SERVICE_SHOW,
    SOURCE_AUTOMATION,
    SOURCES_FILTER,
)
from .coordinator import UNREACHABLE_CODES, UnframeoConfigEntry
from .slots import NOT_STORED_CODES, app_too_old, chooses_ids

_LOGGER = logging.getLogger(__name__)

MAX_BYTES = 64 * 1024 * 1024
URL_TIMEOUT = 60
SNIFF_BYTES = 512
SOURCES = (ATTR_FILE, ATTR_URL, ATTR_CAMERA)
ONE_SOURCE = "give exactly one of file, url or camera_entity_id"
MAX_DELETE = 100
# unframeo parses ids as int64; phone-app photos have negative ids.
MIN_ID = -(2**63)
MAX_ID = 2**63 - 1
SLOT = r"^[A-Za-z0-9_.-]{1,64}\Z"
MISSING_PERMISSION = (
    "This frame has not allowed Home Assistant to delete photos. Open the "
    "Frameo page and select Allow deleting photos, then approve on the frame."
)
MISSING_VIEW_PERMISSION = (
    "This frame has not allowed Home Assistant to view its photos. Open the "
    "Frameo page and select Allow deleting photos (it includes viewing), then "
    "approve on the frame."
)
# Chosen ids stay below 2^53, so they survive any JSON reader exactly.
MAX_CHOSEN_ID = 2**53 - 1


def _photo_id(value: Any) -> int:
    """A photo id: an integer, or a string of one (templates render ids as
    strings). Not cv.positive_int, which turns True into 1 and takes floats."""
    if isinstance(value, bool) or not isinstance(value, (int, str)):
        raise vol.Invalid(f"{value!r} is not a photo id")
    if isinstance(value, str):
        text = value.strip()
        digits = text[1:] if text.startswith("-") else text
        if not digits.isdigit() or not digits.isascii():
            raise vol.Invalid(f"{value!r} is not a photo id")
        value = int(text)
    if value == 0 or not MIN_ID <= value <= MAX_ID:
        raise vol.Invalid(f"{value} is not a photo id")
    return value


def _photo_ids(value: Any) -> list[int]:
    items = value if isinstance(value, list) else [value]
    if not 1 <= len(items) <= MAX_DELETE:
        raise vol.Invalid(f"give between 1 and {MAX_DELETE} photo ids")
    result: list[int] = []
    for item in items:
        photo_id = _photo_id(item)
        if photo_id not in result:
            result.append(photo_id)
    return result


DELETE_SCHEMA = vol.Schema(
    {
        vol.Optional(ATTR_FRAME): cv.string,
        vol.Required(ATTR_IDS): _photo_ids,
    }
)

FRAME_SCHEMA = vol.Schema({vol.Optional(ATTR_FRAME): cv.string})

DELETE_SENT_SCHEMA = vol.Schema(
    {
        vol.Optional(ATTR_FRAME): cv.string,
        vol.Optional(ATTR_OLDER_THAN): cv.positive_time_period,
        vol.Optional(ATTR_SLOT): vol.All(
            cv.string, vol.Match(SLOT, msg="slot must be 1-64 of A-Z a-z 0-9 _ . -")
        ),
        vol.Optional(ATTR_SOURCE, default=SOURCE_AUTOMATION): vol.In(SOURCES_FILTER),
    }
)

SEND_SCHEMA = vol.All(
    vol.Schema(
        {
            vol.Optional(ATTR_FRAME): cv.string,
            vol.Exclusive(ATTR_FILE, "source", msg=ONE_SOURCE): vol.All(
                cv.string, vol.Length(min=1, msg="file must not be empty")
            ),
            vol.Exclusive(ATTR_URL, "source", msg=ONE_SOURCE): cv.url,
            vol.Exclusive(ATTR_CAMERA, "source", msg=ONE_SOURCE): cv.entity_id,
            vol.Optional(ATTR_CAPTION): cv.string,
            vol.Optional(ATTR_FIT, default=False): cv.boolean,
            vol.Optional(ATTR_REPLACE): vol.All(
                cv.string,
                vol.Match(SLOT, msg="replace must be 1-64 of A-Z a-z 0-9 _ . -"),
            ),
        }
    ),
    cv.has_at_least_one_key(*SOURCES),
)


# Picture signatures Go's http.DetectContentType checks before its text rule.
IMAGE_SIGNATURES = (
    b"\xff\xd8\xff",
    b"\x89PNG\r\n\x1a\n",
    b"GIF87a",
    b"GIF89a",
    b"BM",
    b"\x00\x00\x01\x00",
)


def _looks_like_text(head: bytes) -> bool:
    """Whether Go's http.DetectContentType, which unframeo uses for URLs,
    would call this text: not a known picture signature, and no byte that
    only binary data contains."""
    if head.startswith(IMAGE_SIGNATURES) or (
        head[:4] == b"RIFF" and head[8:14] == b"WEBPVP"
    ):
        return False
    return not any(
        b <= 0x08 or b == 0x0B or 0x0E <= b <= 0x1A or 0x1C <= b <= 0x1F for b in head
    )


def _picture_type(content_type: str | None) -> str | None:
    if not content_type:
        return None
    mt = content_type.split(";", 1)[0].strip().lower()
    return mt or None


def _not_a_picture(media_type: str | None) -> bool:
    """Whether a declared or guessed type rules out a picture. No type, or a
    generic binary one, leaves it to the content."""
    return media_type is not None and not (
        media_type.startswith("image/") or media_type == "application/octet-stream"
    )


def _safe_url(url: str) -> str:
    """The URL without credentials, query or fragment, for messages and logs."""
    try:
        return str(URL(url).with_user(None).with_query(None).with_fragment(None))
    except ValueError:
        return "the URL"


@callback
def async_setup_services(hass: HomeAssistant) -> None:
    async def send(call: ServiceCall) -> ServiceResponse:
        return await _async_send(hass, call)

    async def delete(call: ServiceCall) -> ServiceResponse:
        return await _async_delete(hass, call)

    async def list_photos(call: ServiceCall) -> ServiceResponse:
        return await _async_list_photos(hass, call)

    async def hide(call: ServiceCall) -> ServiceResponse:
        return await _async_visibility(hass, call, visible=False)

    async def show(call: ServiceCall) -> ServiceResponse:
        return await _async_visibility(hass, call, visible=True)

    async def delete_sent(call: ServiceCall) -> ServiceResponse:
        return await _async_delete_sent(hass, call)

    hass.services.async_register(
        DOMAIN,
        SERVICE_SEND,
        send,
        schema=SEND_SCHEMA,
        supports_response=SupportsResponse.OPTIONAL,
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_DELETE,
        delete,
        schema=DELETE_SCHEMA,
        supports_response=SupportsResponse.OPTIONAL,
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_LIST_PHOTOS,
        list_photos,
        schema=FRAME_SCHEMA,
        supports_response=SupportsResponse.ONLY,
    )
    for name, handler in ((SERVICE_HIDE, hide), (SERVICE_SHOW, show)):
        hass.services.async_register(
            DOMAIN,
            name,
            handler,
            schema=DELETE_SCHEMA,
            supports_response=SupportsResponse.OPTIONAL,
        )
    hass.services.async_register(
        DOMAIN,
        SERVICE_DELETE_SENT,
        delete_sent,
        schema=DELETE_SENT_SCHEMA,
        supports_response=SupportsResponse.OPTIONAL,
    )


def _target(
    hass: HomeAssistant, device_id: str | None
) -> tuple[UnframeoConfigEntry, str | None]:
    """The config entry to send through, and the frame's local name."""
    entries: list[UnframeoConfigEntry] = [
        e
        for e in hass.config_entries.async_entries(DOMAIN)
        if e.state is ConfigEntryState.LOADED
    ]
    if not entries:
        raise ServiceValidationError("The unframeo app is not set up or not loaded")
    if device_id is None:
        if len(entries) > 1:
            raise ServiceValidationError("Choose a frame: more than one app is set up")
        return entries[0], None

    device = dr.async_get(hass).async_get(device_id)
    if device is None:
        raise ServiceValidationError(f"No frame device with id {device_id}")
    for entry in entries:
        if entry.entry_id not in device.config_entries:
            continue
        for domain, peer_id in device.identifiers:
            if domain != DOMAIN:
                continue
            frame = entry.runtime_data.status.frame_by_peer(peer_id)
            if frame is not None:
                return entry, frame["name"]
    raise ServiceValidationError(f"{device.name} is not a paired frame")


def _device_for(
    hass: HomeAssistant, entry: UnframeoConfigEntry, peer_id: str | None
) -> str | None:
    if not peer_id:
        return None
    device = dr.async_get(hass).async_get_device_by_identifier(
        (DOMAIN, peer_id), entry.entry_id
    )
    return device.id if device else None


def _read_file(hass: HomeAssistant, path: str) -> tuple[bytes, int]:
    if not hass.config.is_allowed_path(path):
        raise ServiceValidationError(
            f"{path} is not in allowlist_external_dirs, so it cannot be sent"
        )
    if _not_a_picture(guessed := mimetypes.guess_type(path)[0]):
        raise ServiceValidationError(f"{path} is not a picture ({guessed})")
    p = Path(path)
    if not p.is_file():
        raise ServiceValidationError(f"{path} is not a file")
    st = p.stat()
    if st.st_size > MAX_BYTES:
        raise ServiceValidationError(f"{path} is larger than {MAX_BYTES} bytes")
    if st.st_size == 0:
        raise ServiceValidationError(f"{path} is empty")
    data = p.read_bytes()
    if _looks_like_text(data[:SNIFF_BYTES]):
        raise ServiceValidationError(f"{path} is not a picture: it looks like text")
    return data, int(st.st_mtime * 1000)


async def _fetch_url(hass: HomeAssistant, url: str) -> tuple[bytes, str, int | None]:
    session = async_get_clientsession(hass)
    shown = _safe_url(url)
    try:
        async with session.get(url, timeout=ClientTimeout(total=URL_TIMEOUT)) as resp:
            if resp.status >= 400:
                raise HomeAssistantError(f"{shown} answered HTTP {resp.status}")
            declared = _picture_type(resp.headers.get("Content-Type"))
            if _not_a_picture(declared):
                raise HomeAssistantError(f"{shown} is not a picture ({declared})")
            body = bytearray()
            async for chunk in resp.content.iter_chunked(256 * 1024):
                body.extend(chunk)
                if len(body) > MAX_BYTES:
                    raise HomeAssistantError(
                        f"{shown} is larger than {MAX_BYTES} bytes"
                    )
            taken = None
            if last_modified := resp.headers.get("Last-Modified"):
                try:
                    taken = int(parsedate_to_datetime(last_modified).timestamp() * 1000)
                except (TypeError, ValueError):
                    taken = None
    except TimeoutError as err:
        raise HomeAssistantError(f"Could not fetch {shown}: timed out") from err
    except ClientError as err:
        # aiohttp's messages can include the full URL, so only the kind is shown.
        raise HomeAssistantError(
            f"Could not fetch {shown}: {type(err).__name__}"
        ) from err
    if not body:
        raise HomeAssistantError(f"{shown} returned nothing")
    if _looks_like_text(bytes(body[:SNIFF_BYTES])):
        raise HomeAssistantError(f"{shown} is not a picture: it looks like text")
    content_type = (
        declared if declared and declared.startswith("image/") else None
    ) or "application/octet-stream"
    return bytes(body), content_type, taken


async def _async_send(hass: HomeAssistant, call: ServiceCall) -> ServiceResponse:
    entry, frame = _target(hass, call.data.get(ATTR_FRAME))
    taken: int | None = None

    if ATTR_FILE in call.data:
        path = call.data[ATTR_FILE]
        data, taken = await hass.async_add_executor_job(_read_file, hass, path)
        filename = Path(path).name
        content_type = mimetypes.guess_type(filename)[0] or "application/octet-stream"
    elif ATTR_URL in call.data:
        url = call.data[ATTR_URL]
        data, content_type, taken = await _fetch_url(hass, url)
        filename = PurePosixPath(urlparse(url).path).name or "photo"
    else:
        image = await camera.async_get_image(hass, call.data[ATTR_CAMERA])
        data, content_type = image.content, image.content_type
        ext = mimetypes.guess_extension(content_type) or ".jpg"
        filename = f"snapshot{ext}"

    try:
        return await async_send_photo(
            hass,
            entry,
            frame,
            data,
            filename=filename,
            content_type=content_type,
            taken=taken,
            caption=call.data.get(ATTR_CAPTION),
            fit=call.data[ATTR_FIT],
            slot=call.data.get(ATTR_REPLACE),
        )
    except UnframeoApiError as err:
        raise HomeAssistantError(str(err)) from err


async def async_send_photo(
    hass: HomeAssistant,
    entry: UnframeoConfigEntry,
    frame: str | None,
    data: bytes,
    *,
    filename: str,
    content_type: str,
    taken: int | None = None,
    caption: str | None = None,
    fit: bool = False,
    slot: str | None = None,
    source: str = SOURCE_AUTOMATION,
) -> dict[str, Any]:
    """Send one photo and do the bookkeeping: frame state, sent history,
    replace slot, photo count. Used by unframeo.send and by email. Raises
    UnframeoApiError with the app's code."""
    coordinator = entry.runtime_data.info
    status = entry.runtime_data.status
    slots = entry.runtime_data.slots
    target = frame or (status.data or {}).get("default_frame")
    version = (status.data or {}).get("version")
    # A replace send files the photo under an id chosen and stored first, so a
    # lost answer still leaves an id to delete (PLAN.md 17.2).
    chosen: int | None = None
    known = _frame_named(status, target) if target else _only_frame(status)
    if slot and known and chooses_ids(version):
        chosen = secrets.randbelow(MAX_CHOSEN_ID) + 1
        await slots.async_begin(known["peer_id"], slot, chosen)
    try:
        result = await entry.runtime_data.api.send(
            data,
            filename=filename,
            content_type=content_type,
            taken_ms=taken,
            caption=caption,
            fit=fit,
            frame=frame,
            photo_id=chosen,
        )
    except BaseException as err:
        if chosen is not None and known and slot:
            stored = not (
                isinstance(err, UnframeoApiError) and err.code in NOT_STORED_CODES
            )
            await slots.async_failed(
                known["peer_id"], slot, chosen, known["name"], stored=stored
            )
        if (
            isinstance(err, UnframeoApiError)
            and target
            and err.code in UNREACHABLE_CODES
        ):
            coordinator.record_send(target, ok=False, when=dt_util.utcnow())
        raise
    sent_to = result.get("frame") or target or ""
    photo_id = result["id"]
    now = dt_util.utcnow()
    coordinator.record_send(sent_to, ok=True, when=now, photo_id=photo_id)
    frame_info = _frame_named(status, sent_to)
    if frame_info is None:
        # Paired since the last status refresh (once a minute): look again
        # rather than lose the photo from its replace slot.
        await status.async_refresh()
        frame_info = _frame_named(status, sent_to)
    peer_id = frame_info["peer_id"] if frame_info else None
    response: dict[str, Any] = {
        "id": photo_id,
        "frame": _device_for(hass, entry, peer_id),
    }
    if peer_id:
        await entry.runtime_data.history.async_record(
            peer_id, photo_id, now, slot, source=source
        )
    if slot:
        replaced = None
        if peer_id:
            outcome = await slots.async_replace(
                entry.runtime_data.api,
                peer_id=peer_id,
                frame=sent_to,
                slot=slot,
                new_id=photo_id,
                app_version=version,
            )
            replaced = outcome.replaced
        else:
            _LOGGER.warning("Sent to %s, which the app does not list", sent_to)
        response["replaced"] = replaced
    elif peer_id:
        await slots.async_retry_others(
            entry.runtime_data.api, peer_id=peer_id, frame=sent_to, app_version=version
        )
    # After any slot delete: the app runs one command at a time, so a listing
    # asked for sooner would count the replaced photo too.
    entry.runtime_data.photos.async_schedule_refresh()
    return response


def _frame_named(status: Any, name: str) -> dict[str, Any] | None:
    return next((f for f in status.frames() if f["name"] == name), None)


def _only_frame(status: Any) -> dict[str, Any] | None:
    frames = status.frames()
    return frames[0] if len(frames) == 1 else None


def _one_frame(
    entry: UnframeoConfigEntry, frame: str | None, minimum: str
) -> dict[str, Any]:
    """The frame an id-based action applies to, with the app checked for
    `minimum`. Ids are only meaningful on the frame they came from."""
    status = entry.runtime_data.status
    if app_too_old((status.data or {}).get("version"), minimum):
        raise HomeAssistantError(
            f"Update the unframeo app to {minimum} or later for this action"
        )
    if frame is None:
        if len(status.frames()) > 1:
            raise ServiceValidationError(
                "Choose a frame: more than one frame is paired"
            )
        found = _only_frame(status)
    else:
        found = _frame_named(status, frame)
    if found is None:
        raise ServiceValidationError("No frame is paired")
    return found


async def _async_list_photos(hass: HomeAssistant, call: ServiceCall) -> ServiceResponse:
    entry, frame = _target(hass, call.data.get(ATTR_FRAME))
    found = _one_frame(entry, frame, MIN_PHOTOS_VERSION)
    try:
        body = await entry.runtime_data.api.photos(found["name"])
    except UnframeoApiError as err:
        if err.code == "missing_permission":
            raise ServiceValidationError(MISSING_VIEW_PERMISSION) from err
        raise HomeAssistantError(str(err)) from err
    return {
        "frame": _device_for(hass, entry, found["peer_id"]),
        "photos": body.get("photos") or [],
    }


async def _async_visibility(
    hass: HomeAssistant, call: ServiceCall, *, visible: bool
) -> ServiceResponse:
    entry, frame = _target(hass, call.data.get(ATTR_FRAME))
    found = _one_frame(entry, frame, MIN_PHOTOS_VERSION)
    ids: list[int] = call.data[ATTR_IDS]
    api = entry.runtime_data.api
    try:
        await (api.show if visible else api.hide)(ids, found["name"])
    except UnframeoApiError as err:
        if err.code == "missing_permission":
            raise ServiceValidationError(MISSING_PERMISSION) from err
        raise HomeAssistantError(str(err)) from err
    entry.runtime_data.photos.async_schedule_refresh()
    return {"requested": len(ids)}


async def _forget(entry: UnframeoConfigEntry, peer_id: str, ids: list[int]) -> None:
    """Ids gone from the frame leave the history and the replace slots."""
    if ids:
        await entry.runtime_data.history.async_forget(peer_id, ids)
        await entry.runtime_data.slots.async_forget_ids(peer_id, ids)


async def _async_delete_sent(hass: HomeAssistant, call: ServiceCall) -> ServiceResponse:
    entry, frame = _target(hass, call.data.get(ATTR_FRAME))
    found = _one_frame(entry, frame, MIN_PHOTOS_VERSION)
    name, peer_id = found["name"], found["peer_id"]
    older: timedelta | None = call.data.get(ATTR_OLDER_THAN)
    candidates = entry.runtime_data.history.select(
        peer_id,
        before=dt_util.utcnow() - older if older is not None else None,
        slot=call.data.get(ATTR_SLOT),
        source=call.data[ATTR_SOURCE],
    )
    if not candidates:
        return {"deleted": 0, "already_gone": 0}
    api = entry.runtime_data.api
    try:
        body = await api.photos(name)
    except UnframeoApiError as err:
        # Managing photos includes viewing them, so this refusal is final.
        if err.code == "missing_permission":
            raise ServiceValidationError(MISSING_PERMISSION) from err
        raise HomeAssistantError(f"Could not list {name}: {err}") from err
    on_frame = {int(p["id"]) for p in body.get("photos") or [] if isinstance(p, dict)}
    todo = [i for i in candidates if i in on_frame]
    gone = [i for i in candidates if i not in on_frame]
    await _forget(entry, peer_id, gone)
    deleted = 0
    try:
        for start in range(0, len(todo), MAX_DELETE):
            chunk = todo[start : start + MAX_DELETE]
            try:
                await api.delete(chunk, name)
            except UnframeoApiError as err:
                if err.code == "missing_permission":
                    raise ServiceValidationError(MISSING_PERMISSION) from err
                raise HomeAssistantError(
                    f"Deleted {deleted} of {len(todo)} photos, then: {err}"
                ) from err
            await _forget(entry, peer_id, chunk)
            deleted += len(chunk)
    finally:
        entry.runtime_data.photos.async_schedule_refresh()
    return {"deleted": deleted, "already_gone": len(gone)}


async def _async_delete(hass: HomeAssistant, call: ServiceCall) -> ServiceResponse:
    entry, frame = _target(hass, call.data.get(ATTR_FRAME))
    status = entry.runtime_data.status
    if frame is None and len(status.frames()) > 1:
        # Ids are only meaningful on the frame they came from.
        raise ServiceValidationError("Choose a frame: more than one frame is paired")
    if app_too_old((status.data or {}).get("version")):
        raise HomeAssistantError(
            f"Update the unframeo app to {MIN_DELETE_VERSION} or later to delete photos"
        )
    ids: list[int] = call.data[ATTR_IDS]
    try:
        await entry.runtime_data.api.delete(ids, frame)
    except UnframeoApiError as err:
        if err.code == "missing_permission":
            raise ServiceValidationError(MISSING_PERMISSION) from err
        if err.code == "missing_photo" and len(ids) == 1:
            # D3: a single missing id counts as already deleted.
            _LOGGER.warning(
                "Photo %s was not on %s: treated as already deleted",
                ids[0],
                frame or "the default frame",
            )
            await _forget_deleted(entry, frame, ids)
            return {"requested": 1, "missing": ids}
        if err.code == "missing_photo":
            raise HomeAssistantError(
                f"The frame has no photo with one of the ids {ids}"
            ) from err
        if err.code == "timeout":
            raise HomeAssistantError(
                "The delete timed out: the frame may or may not have deleted the photos"
            ) from err
        raise HomeAssistantError(str(err)) from err
    await _forget_deleted(entry, frame, ids)
    return {"requested": len(ids)}


async def _forget_deleted(
    entry: UnframeoConfigEntry, frame: str | None, ids: list[int]
) -> None:
    status = entry.runtime_data.status
    name = frame or (status.data or {}).get("default_frame")
    found = _frame_named(status, name) if name else _only_frame(status)
    if found:
        await _forget(entry, found["peer_id"], ids)
    entry.runtime_data.photos.async_schedule_refresh()
