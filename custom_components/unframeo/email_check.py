"""One check of one mailbox: find new emails, check the sender, send the
pictures, mark the email done (PLAN.md 20.2 to 20.4)."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from email import policy
from email.message import EmailMessage
from email.parser import BytesParser
from email.utils import getaddresses
import logging
import re
from typing import TYPE_CHECKING, Any

from homeassistant.config_entries import ConfigSubentry
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

from .api import UnframeoApiError
from .const import (
    CONF_CAPTION_SUBJECT,
    CONF_DAILY_CAP,
    CONF_FOLDER,
    CONF_MOVE_TO,
    CONF_PASSWORD,
    CONF_PORT,
    CONF_SENDERS,
    CONF_SERVER,
    CONF_TRUST_MAILBOX,
    CONF_TRUSTED_SERVER,
    CONF_USERNAME,
    EVENT_EMAIL,
    SOURCE_EMAIL,
)
from .coordinator import UNREACHABLE_CODES
from .mailbox import Header, Mailbox, MailboxError
from .services import async_send_photo

if TYPE_CHECKING:
    from .coordinator import UnframeoConfigEntry
    from .mailbox_coordinator import MailboxStore

_LOGGER = logging.getLogger(__name__)

MAX_MESSAGE_BYTES = 40 * 1024 * 1024
MAX_PICTURE_BYTES = 25 * 1024 * 1024
MAX_PER_EMAIL = 20
# The first try and three retries at later checks.
MAX_TRIES = 4
GIVE_UP = timedelta(hours=24)
DAY = timedelta(hours=24)
CAPTION_MAX = 100
# The frame cannot take a photo now: stop the check, try at the next one.
FRAME_CODES = UNREACHABLE_CODES | {"not_paired"}
# The app cannot take a command now: stop, and do not hold it against the
# picture (PLAN.md 20.9, 5).
APP_CODES = {"busy", "cannot_connect", "unauthorised"}

_PREFIX = re.compile(r"^(?:\s*(?:re|fwd?|fw)\s*:)+", re.IGNORECASE)
_COMMENT = re.compile(r"\([^()]*\)")
_HEIF = {b"heic", b"heix", b"hevc", b"hevx", b"heim", b"heis", b"mif1", b"msf1"}


def clean_caption(subject: str) -> str | None:
    """The subject without reply and forward prefixes, at most CAPTION_MAX
    characters cut at a word (PLAN.md 20.9, 9)."""
    text = " ".join(_PREFIX.sub("", subject or "").split())
    if not text:
        return None
    if len(text) <= CAPTION_MAX:
        return text
    words: list[str] = []
    for word in text.split(" "):
        if len(" ".join([*words, word]) + " …") > CAPTION_MAX:
            break
        words.append(word)
    return (" ".join(words) + " …") if words else text[: CAPTION_MAX - 1] + "…"


def sender_address(msg: EmailMessage) -> str | None:
    """The one address in From, lowercased; None if there are several or
    none."""
    found = [a for _, a in getaddresses(msg.get_all("From", [])) if "@" in a]
    return found[0].lower() if len(found) == 1 else None


def _results(value: str) -> tuple[str, list[tuple[str, str, dict[str, str]]]]:
    """An Authentication-Results value as (authserv-id, [(method, result,
    properties)]), comments removed, all lowercase (RFC 8601)."""
    text = _COMMENT.sub(" ", str(value)).lower()
    head, *parts = text.split(";")
    tokens = head.split()
    results = []
    for part in parts:
        words = part.split()
        if not words or "=" not in words[0]:
            continue
        method, _, result = words[0].partition("=")
        props = dict(w.partition("=")[::2] for w in words[1:] if "=" in w)
        results.append((method, result, props))
    return (tokens[0] if tokens else ""), results


def authenticated(msg: EmailMessage, sender: str, trusted: str) -> bool:
    """Whether the trusted server passed DMARC for the sender's domain, or
    DKIM signed by that domain. Only headers that server wrote count, the
    newest (topmost) of them (PLAN.md 20.2)."""
    domain = sender.rpartition("@")[2]
    for value in msg.get_all("Authentication-Results", []):
        server, results = _results(value)
        if server != trusted.lower():
            continue
        for method, result, props in results:
            if result != "pass":
                continue
            if method == "dmarc" and props.get("header.from", domain) == domain:
                return True
            if method == "dkim" and domain in (
                props.get("header.d"),
                props.get("header.i", "").rpartition("@")[2],
            ):
                return True
        return False
    return False


def picture_type(data: bytes) -> str | None:
    """The picture type from the bytes themselves, not the declared type or
    name. None if it is not a picture the frame takes."""
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    if data[4:8] == b"ftyp" and data[8:12] in _HEIF:
        return "image/heic"
    return None


@dataclass
class Picture:
    index: int
    filename: str | None
    data: bytes
    content_type: str | None
    refused: str | None = None


def pictures(msg: EmailMessage) -> list[Picture]:
    """Every attachment, in order, with the reason it is refused if it is.
    Inline parts (signature logos, tracking pixels) are not attachments and
    are left out (PLAN.md 20.9, 2)."""
    found: list[Picture] = []
    accepted = 0
    for part in msg.walk():
        if part.is_multipart() or part.get_content_disposition() != "attachment":
            continue
        data = part.get_payload(decode=True) or b""
        kind = picture_type(data)
        pic = Picture(len(found), part.get_filename(), data, kind)
        if kind is None:
            pic.refused = "not_a_picture"
        elif len(data) > MAX_PICTURE_BYTES:
            pic.refused = "too_big"
        elif accepted >= MAX_PER_EMAIL:
            pic.refused = "too_many"
        else:
            accepted += 1
        found.append(pic)
    return found


@dataclass
class CheckResult:
    """What a check did, for the entities."""

    last_email: datetime | None = None
    sent: int = 0
    refused: int = 0


class EmailCheck:
    """One check. `cap_warned` says the daily cap was already logged at the
    last check, so it is logged once while it lasts."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry: UnframeoConfigEntry,
        subentry: ConfigSubentry,
        store: MailboxStore,
        frame: dict[str, Any],
        device_id: str | None,
        *,
        cap_warned: bool = False,
    ) -> None:
        self.hass = hass
        self.entry = entry
        self.data = subentry.data
        self.title = subentry.title
        self.store = store
        self.frame = frame
        self.device_id = device_id
        self.result = CheckResult()
        self.cap_warned = cap_warned
        self.cap_reached = False
        self.box = Mailbox(
            self.data[CONF_SERVER],
            self.data[CONF_PORT],
            self.data[CONF_USERNAME],
            self.data[CONF_PASSWORD],
            self.data[CONF_FOLDER],
        )

    async def _run(self, func, *args):
        return await self.hass.async_add_executor_job(func, *args)

    async def async_run(self) -> CheckResult:
        """Raises MailboxError (MailboxAuthError for a refused login)."""
        await self._run(self.box.open)
        try:
            for uid in await self._run(self.box.unseen):
                if await self._email(uid):
                    break
        finally:
            await self._run(self.box.close)
            self.store.prune(dt_util.utcnow())
            await self.store.async_save()
        return self.result

    async def _email(self, uid: int) -> bool:
        """Handle one email. True stops the check (frame or app not ready,
        or the daily cap reached)."""
        head: Header = await self._run(self.box.header, uid)
        msg = BytesParser(policy=policy.default).parsebytes(head.raw, headersonly=True)
        key = str(msg.get("Message-ID") or "").strip()
        if not key:
            key = f"uid:{self.box.uidvalidity}:{uid}"
        now = dt_util.utcnow()
        record = self.store.email(key, now)
        if record["done"]:
            if not record.get("whole"):
                await self._mark(uid)  # sent before, but marking it failed
            return False
        sender = sender_address(msg)
        subject = str(msg.get("Subject") or "")
        reason = self._refuse_whole(msg, sender, head.size)
        if reason:
            record.update(done=True, whole=True)
            await self.store.async_save()
            _LOGGER.warning(
                "Email to %s from %s not sent to the frame: %s",
                self.title,
                sender or "no single sender",
                reason,
            )
            self._fire(sender, subject, [], [{"filename": None, "reason": reason}])
            return False
        assert sender is not None
        raw = await self._run(self.box.body, uid)
        full = BytesParser(policy=policy.default).parsebytes(raw)
        pics = pictures(full)
        caption = clean_caption(subject) if self.data[CONF_CAPTION_SUBJECT] else None
        for pic in pics:
            if pic.refused or self._resolved(record, pic.index):
                continue
            stop = await self._send(record, pic, caption, now)
            if stop:
                return True
        if any(not p.refused and not self._resolved(record, p.index) for p in pics):
            await self.store.async_save()
            return False  # a picture waits for a retry at the next check
        sent = [
            record["sent"][str(p.index)] for p in pics if str(p.index) in record["sent"]
        ]
        refused = [
            {
                "filename": p.filename,
                "reason": p.refused or record["refused"][str(p.index)],
            }
            for p in pics
            if p.refused or str(p.index) in record["refused"]
        ]
        record["done"] = True
        await self.store.async_save()
        await self._mark(uid)
        self.result = CheckResult(now, len(sent), len(refused))
        self._fire(sender, subject, sent, refused)
        return False

    def _refuse_whole(
        self, msg: EmailMessage, sender: str | None, size: int
    ) -> str | None:
        if sender is None:
            return "bad_sender"
        if sender not in {s.lower() for s in self.data[CONF_SENDERS]}:
            return "not_allowed"
        if not self.data[CONF_TRUST_MAILBOX] and not authenticated(
            msg, sender, self.data[CONF_TRUSTED_SERVER]
        ):
            return "not_authenticated"
        if size > MAX_MESSAGE_BYTES:
            return "too_big"
        return None

    @staticmethod
    def _resolved(record: dict[str, Any], index: int) -> bool:
        return str(index) in record["sent"] or str(index) in record["refused"]

    async def _send(
        self, record: dict[str, Any], pic: Picture, caption: str | None, now: datetime
    ) -> bool:
        """Send one picture. True stops the check."""
        idx = str(pic.index)
        since = record["unreachable_since"]
        if since and now - datetime.fromisoformat(since) >= GIVE_UP:
            record["refused"][idx] = "frame_unreachable"
            await self.store.async_save()
            return False
        if self.store.sends_since(now - DAY) >= self.data[CONF_DAILY_CAP]:
            if not (self.cap_warned or self.cap_reached):
                _LOGGER.warning(
                    "%s reached its daily cap of %s pictures: the rest wait",
                    self.title,
                    self.data[CONF_DAILY_CAP],
                )
            self.cap_reached = True
            return True
        try:
            response = await async_send_photo(
                self.hass,
                self.entry,
                self.frame["name"],
                pic.data,
                filename=pic.filename or f"photo{pic.index + 1}",
                content_type=pic.content_type or "application/octet-stream",
                caption=caption,
                source=SOURCE_EMAIL,
            )
        except UnframeoApiError as err:
            if err.code in FRAME_CODES:
                record["unreachable_since"] = since or now.isoformat()
                await self.store.async_save()
                _LOGGER.info("Frame not reachable for email pictures: %s", err)
                return True
            if err.code in APP_CODES:
                _LOGGER.debug("App not ready for email pictures: %s", err)
                return True
            tries = record["tries"].get(idx, 0) + 1
            record["tries"][idx] = tries
            if tries >= MAX_TRIES:
                record["refused"][idx] = "send_failed"
            _LOGGER.warning(
                "Sending %s from an email failed (%s of %s tries): %s",
                pic.filename,
                tries,
                MAX_TRIES,
                err,
            )
            await self.store.async_save()
            return False
        record["sent"][idx] = response["id"]
        record["unreachable_since"] = None
        self.store.record_send(now)
        await self.store.async_save()
        return False

    async def _mark(self, uid: int) -> None:
        try:
            await self._run(self.box.mark_seen, uid)
            if self.data[CONF_MOVE_TO]:
                await self._run(self.box.move, uid, self.data[CONF_MOVE_TO])
        except MailboxError as err:
            _LOGGER.warning("Could not mark an email done in %s: %s", self.title, err)

    def _fire(
        self,
        sender: str | None,
        subject: str,
        sent: list[int],
        refused: list[dict[str, Any]],
    ) -> None:
        self.hass.bus.async_fire(
            EVENT_EMAIL,
            {
                "mailbox": self.title,
                "frame": self.device_id,
                "sender": sender,
                "subject": subject,
                "sent": sent,
                "refused": refused,
            },
        )
