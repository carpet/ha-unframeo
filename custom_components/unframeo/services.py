"""The unframeo.send and unframeo.delete actions."""

from __future__ import annotations

from email.utils import parsedate_to_datetime
import logging
import mimetypes
from pathlib import Path, PurePosixPath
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
    ATTR_REPLACE,
    ATTR_URL,
    DOMAIN,
    MIN_DELETE_VERSION,
    SERVICE_DELETE,
    SERVICE_SEND,
)
from .coordinator import UNREACHABLE_CODES, UnframeoConfigEntry
from .slots import app_too_old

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


def _device_for(hass: HomeAssistant, peer_id: str | None) -> str | None:
    if not peer_id:
        return None
    device = dr.async_get(hass).async_get_device(identifiers={(DOMAIN, peer_id)})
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

    coordinator = entry.runtime_data.info
    target = frame or entry.runtime_data.status.data.get("default_frame")
    try:
        result = await entry.runtime_data.api.send(
            data,
            filename=filename,
            content_type=content_type,
            taken_ms=taken,
            caption=call.data.get(ATTR_CAPTION),
            fit=call.data[ATTR_FIT],
            frame=frame,
        )
    except UnframeoApiError as err:
        if target and err.code in UNREACHABLE_CODES:
            coordinator.record_send(target, ok=False, when=dt_util.utcnow())
        raise HomeAssistantError(str(err)) from err
    sent_to = result.get("frame") or target or ""
    photo_id = result["id"]
    coordinator.record_send(sent_to, ok=True, when=dt_util.utcnow(), photo_id=photo_id)
    status = entry.runtime_data.status
    frame_info = _frame_named(status, sent_to)
    if frame_info is None:
        # Paired since the last status refresh (once a minute): look again
        # rather than lose the photo from its replace slot.
        await status.async_refresh()
        frame_info = _frame_named(status, sent_to)
    peer_id = frame_info["peer_id"] if frame_info else None
    response: dict[str, Any] = {"id": photo_id, "frame": _device_for(hass, peer_id)}
    version = (status.data or {}).get("version")
    slots = entry.runtime_data.slots
    if ATTR_REPLACE in call.data:
        replaced = None
        if peer_id:
            outcome = await slots.async_replace(
                entry.runtime_data.api,
                peer_id=peer_id,
                frame=sent_to,
                slot=call.data[ATTR_REPLACE],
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
    return response


def _frame_named(status: Any, name: str) -> dict[str, Any] | None:
    return next((f for f in status.frames() if f["name"] == name), None)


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
    return {"requested": len(ids)}
