"""One check of one mailbox: find new emails, check the sender, send the
pictures, mark the email done (PLAN.md 20.2 to 20.4)."""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
from datetime import datetime, timedelta
from email import policy
from email.errors import MisplacedEnvelopeHeaderDefect
from email.message import EmailMessage
from email.parser import BytesParser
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
AUTH_RESULTS = "Authentication-Results"
_ADDRESS = r"([a-z0-9!#$%&'*+/=?^_`{|}~.-]+@[a-z0-9.-]+)"
# `address` or `name <address>`. The name is words, quoted strings and simple
# comments; an unquoted @ < > , ; : in it is refused, as mail servers differ
# in how they read those.
_FROM = re.compile(
    r"[ \t]*(?:"
    r"(?:\"(?:[^\"\\]|\\.)*\"|\([^\"()<>@,;:\\]*\)|[^\"()<>@,;:\\])*"
    rf"<[ \t]*{_ADDRESS}[ \t]*>|{_ADDRESS})[ \t]*",
    re.IGNORECASE | re.ASCII,
)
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


def raw_headers(msg: EmailMessage, name: str) -> list[str]:
    """The values of a header as they arrived, unfolded. Not msg.get_all():
    that decodes encoded words, so text the sender chose could turn into
    syntax, and it raises on some malformed values."""
    return [
        re.sub(r"\r?\n|\r", "", str(value))
        for key, value in msg.raw_items()
        if key.strip().lower() == name.lower()
    ]


def sender_address(msg: EmailMessage) -> str | None:
    """The one address in From, lowercased; None if there is not exactly one
    From header of the plain form (_FROM). Strict, because the provider must
    have read the same address for its verdict to be about this sender."""
    if any(isinstance(d, MisplacedEnvelopeHeaderDefect) for d in msg.defects):
        return None  # a "From :" line, which Python drops and others may read
    values = raw_headers(msg, "From")
    match = _FROM.fullmatch(values[0]) if len(values) == 1 else None
    return (match[1] or match[2]).lower() if match else None


def _comment_end(text: str, start: int) -> int | None:
    """The index after the comment opening at `start`. None if it does not
    end, or if quotes in it hold a bracket or semicolon: quotes mean nothing
    in a comment, so whether the sender or the server wrote those is unclear."""
    depth, quoted, i = 0, False, start
    while i < len(text):
        char = text[i]
        if char == "\\":
            i += 1
        elif char == '"':
            quoted = not quoted
        elif quoted and char in "();":
            return None
        elif char == "(":
            depth += 1
        elif char == ")":
            depth -= 1
            if depth == 0:
                return i + 1
        i += 1
    return None


def _split(text: str) -> list[list[tuple[str | None, str]]] | None:
    """A structured header value as its semicolon-separated parts, each a
    list of words: (name, value) for name=value, else (None, word). Quoted
    strings stay whole and comments are dropped. None if malformed."""
    parts: list[list[tuple[str | None, str]]] = [[]]
    name: str | None = None
    word = ""
    started = quoted = False

    def finish() -> None:
        nonlocal name, word, started, quoted
        if started:
            parts[-1].append((name, word))
        name, word, started, quoted = None, "", False, False

    i = 0
    while i < len(text):
        char = text[i]
        if char == '"':
            started = quoted = True
            i += 1
            while i < len(text) and text[i] != '"':
                if text[i] == "\\":
                    i += 1
                word += text[i : i + 1]
                i += 1
            if i >= len(text):
                return None
        elif char == "(":
            finish()
            end = _comment_end(text, i)
            if end is None:
                return None
            i = end
            continue
        elif char == ")":
            return None
        elif char in " \t":
            finish()
        elif char == ";":
            finish()
            parts.append([])
        elif char == "=" and name is None and word and not quoted:
            name, word = word, ""
        else:
            started = True
            word += char
        i += 1
    finish()
    return parts


def _results(value: str) -> tuple[str, list[tuple[str, str, dict[str, str]]]] | None:
    """An Authentication-Results value as (authserv-id, [(method, result,
    properties)]), all lowercase (RFC 8601). The id is "" if the value starts
    with a result instead. None if malformed."""
    parts = _split(value.lower())
    if parts is None:
        return None
    server = ""
    if parts[0] and parts[0][0][0] is None:
        server = parts.pop(0)[0][1]
    results = []
    for words in parts:
        if not words or words[0][0] is None:
            continue
        method, result = words[0]
        props = {name: text for name, text in words[1:] if name is not None}
        results.append((method.partition("/")[0], result, props))
    return server, results


def newest_server(msg: EmailMessage) -> str:
    """The authserv-id of the topmost Authentication-Results header, or ""."""
    values = raw_headers(msg, AUTH_RESULTS)
    parsed = _results(values[0]) if values else None
    return parsed[0] if parsed else ""


def authenticated(
    msg: EmailMessage, sender: str, trusted: str, *, trust_mailbox: bool = False
) -> bool:
    """Whether the trusted server passed DMARC for the sender's domain, or
    DKIM signed by that domain. Only headers that server wrote can pass, the
    newest (topmost) of them (PLAN.md 20.2). A DMARC fail counts whoever
    wrote it: a forger gains nothing by adding one. With `trust_mailbox`, an
    email the trusted server wrote no verdict for is accepted."""
    domain = sender.rpartition("@")[2]
    verdict: list[tuple[str, str, dict[str, str]]] | None = None
    for value in raw_headers(msg, AUTH_RESULTS):
        parsed = _results(value)
        if parsed is None:
            return False  # it could be the trusted server's own
        server, results = parsed
        if any(m == "dmarc" and result == "fail" for m, result, _ in results):
            return False
        if verdict is None and server and server == trusted.lower():
            verdict = results
    if verdict is None:
        return trust_mailbox
    for method, result, props in verdict:
        if result != "pass":
            continue
        # The domain must be named: without it, the provider may have read
        # another From address than we did.
        if method == "dmarc":
            named = [props.get("header.from", "")]
        elif method == "dkim":
            named = [props.get("header.d", ""), props.get("header.i", "")]
        else:
            continue
        if domain in (n.rpartition("@")[2] for n in named):
            return True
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


def _parts(msg: EmailMessage) -> Iterator[EmailMessage]:
    """The parts of an email, without going into emails attached to it."""
    if msg.get_content_maintype() == "message" or not msg.is_multipart():
        yield msg
        return
    for part in msg.iter_parts():
        yield from _parts(part)


def pictures(msg: EmailMessage) -> list[Picture]:
    """Every attachment, in order, with the reason it is refused if it is.
    Inline parts (signature logos, tracking pixels) are not attachments and
    are left out (PLAN.md 20.9, 2). An attached email is refused whole: the
    pictures in it are someone else's, and nobody checked that sender."""
    found: list[Picture] = []
    accepted = 0
    for part in _parts(msg):
        if part.get_content_disposition() != "attachment":
            continue
        data = b"" if part.is_multipart() else part.get_payload(decode=True) or b""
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
        """Handle one email. True stops the check. An unexpected error skips
        this email only, so it cannot hold up the others; it is tried again
        at later checks, then given up on."""
        key = f"error:{self.box.uidvalidity}:{uid}"
        failed = self.store.data["emails"].get(key)
        if failed and failed["done"]:
            return False
        try:
            return await self._handle(uid)
        except MailboxError:
            raise
        except Exception as err:
            record = self.store.email(key, dt_util.utcnow())
            tries = record["tries"].get("email", 0) + 1
            record["tries"]["email"] = tries
            _LOGGER.warning(
                "Email %s in %s could not be handled (%s of %s tries): %r",
                uid,
                self.title,
                tries,
                MAX_TRIES,
                err,
            )
            if tries >= MAX_TRIES:
                record["done"] = True
                self._fire(None, "", [], [{"filename": None, "reason": "unreadable"}])
            await self.store.async_save()
            return False

    async def _handle(self, uid: int) -> bool:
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
        if not authenticated(
            msg,
            sender,
            self.data[CONF_TRUSTED_SERVER],
            trust_mailbox=self.data[CONF_TRUST_MAILBOX],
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
