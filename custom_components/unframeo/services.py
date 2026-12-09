"""The unframeo.send action."""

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
    ATTR_URL,
    DOMAIN,
    SERVICE_SEND,
)
from .coordinator import UNREACHABLE_CODES, UnframeoConfigEntry

_LOGGER = logging.getLogger(__name__)

MAX_BYTES = 64 * 1024 * 1024
URL_TIMEOUT = 60
SNIFF_BYTES = 512
SOURCES = (ATTR_FILE, ATTR_URL, ATTR_CAMERA)
ONE_SOURCE = "give exactly one of file, url or camera_entity_id"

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

    hass.services.async_register(
        DOMAIN,
        SERVICE_SEND,
        send,
        schema=SEND_SCHEMA,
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
    coordinator.record_send(
        result.get("frame") or target or "", ok=True, when=dt_util.utcnow()
    )
    response: dict[str, Any] = {"id": result["id"]}
    return response
