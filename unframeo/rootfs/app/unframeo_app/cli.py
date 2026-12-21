"""Runs the unframeo CLI, one command at a time, and reads its output.

info, send and list are run with -json. The other commands print only text,
which is parsed as printed at the pinned commit. Exit 0 without the expected
output is treated as an error, so a change upstream fails loudly instead of
being misread.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
import contextlib
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
import json
import logging
from pathlib import Path
import re
from typing import Any

_LOGGER = logging.getLogger(__name__)

PREFIX = "unframeo: "

# Substrings of unframeo's error messages, in the order they are checked.
_ERROR_CODES: tuple[tuple[str, str], ...] = (
    # A refused permission request, whatever reason the frame gave: what a
    # Deny looks like is unknown upstream, so any refusal is a decline.
    ("the frame refused the request to", "declined"),
    ("this pairing may not do that", "missing_permission"),
    ("the frame has no photo with that id", "missing_photo"),
    ("nobody approved the request within", "not_approved"),
    ("the frame declined", "declined"),
    ("this client is not authorised", "not_authorised"),
    ("refused the connection", "unpaired_on_frame"),
    ("did not answer", "unreachable"),
    ("could not be reached on the local network", "unreachable"),
    ("did not recognise that code", "bad_code"),
    ("code was not accepted", "bad_code"),
    ("context deadline exceeded", "timeout"),
    ("no frame is paired yet", "not_paired"),
    ("no default frame is set", "not_paired"),
    ("config: no configuration at", "not_paired"),
)

_PAIRED = re.compile(r"^Paired with (?P<frame>.+)\.$", re.MULTILINE)
_LOCAL = re.compile(r"^the local network at (?P<address>\S+)$")
_RELAY = "the relay"
_REMOVED = re.compile(r"^Removed (?P<n>\d+) item\(s\) from .+\.$", re.MULTILINE)
_HID = re.compile(r"^Hid (?P<n>\d+) item\(s\) on .+\.$", re.MULTILINE)
_SHOWED = re.compile(r"^Showed (?P<n>\d+) item\(s\) on .+\.$", re.MULTILINE)
# get names a preview [<date>_<time>_]<id>_preview.<ext>, with a negative id
# written as n<digits> (main.go photoFileName).
_PREVIEW = re.compile(r"(?:^|_)(?P<id>n?\d+)_preview\.[A-Za-z0-9]+$")
# unframeo parses ids as int64; phone-app photos have negative ids (step 0).
# ASCII digits only: int() would also take other scripts' digits.
ID_TEXT = re.compile(r"^-?[0-9]+\Z")
MIN_ID = -(2**63)
MAX_ID = 2**63 - 1
_ASKED = "Asked "
_ALREADY = "already lets this client manage photos."
_GRANTED = re.compile(r"^Granted\.$", re.MULTILINE)
# unframeo's hint names a shell command, which means nothing in Home Assistant.
_SHELL_HINT = '  ask for it with "unframeo permission'


class UnframeoError(Exception):
    """A command failed. `code` is one of the API's error codes."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class Timeouts:
    """Seconds. Each command's limit is passed to unframeo as -timeout, and
    the child is killed `kill_margin` later if it has not exited."""

    send: float = 600
    info: float = 60
    pair: float = 60
    discover: float = 30
    delete: float = 180  # 120 s acknowledgement wait plus the connection
    visibility: float = 180  # hide and show wait for the same kind of ack
    list: float = 60
    # Up to 20 photos, each asked for up to twice at 6 s a time, so slow ones
    # may not all fit: previews() keeps what arrived before the timeout.
    preview: float = 120
    permission: float = 120  # how long the prompt waits on the frame
    local: float = 30  # name and forget: no connection
    kill_margin: float = 30
    user_lock_wait: float = 120
    poll_lock_wait: float = 5


@dataclass(frozen=True)
class FrameInfo:
    frame: str
    reached_over: str  # "local" or "relay"
    address: str | None
    name: str
    placement: str | None
    screen: tuple[int, int]
    may_view: bool
    may_manage: bool
    max_video: tuple[int, int] | None

    def as_dict(self) -> dict[str, Any]:
        return {
            "frame": self.frame,
            "reached_over": self.reached_over,
            "address": self.address,
            "name": self.name,
            "placement": self.placement,
            "screen": list(self.screen),
            "may_view": self.may_view,
            "may_manage": self.may_manage,
            "max_video": list(self.max_video) if self.max_video else None,
        }


@dataclass(frozen=True)
class SendResult:
    id: int
    frame: str


@dataclass(frozen=True)
class Photo:
    id: int
    kind: str
    taken: datetime | None
    received: datetime | None
    visible: bool

    def as_dict(self) -> dict[str, Any]:
        # Ids can exceed what a JavaScript number holds, so they go out as
        # strings, as unframeo gives them.
        return {
            "id": str(self.id),
            "kind": self.kind,
            "taken": self.taken.isoformat() if self.taken else None,
            "received": self.received.isoformat() if self.received else None,
            "visible": self.visible,
        }


def classify_error(stderr: str) -> str:
    for needle, code in _ERROR_CODES:
        if needle in stderr:
            return code
    return "failed"


def _error_message(stderr: str, returncode: int) -> str:
    """The last error unframeo printed, without its prefix.

    pair also prints a non-error line to stderr, and some errors continue on
    indented lines, so this keeps everything from the last prefixed line on.
    """
    lines = stderr.rstrip("\n").splitlines()
    starts = [i for i, line in enumerate(lines) if line.startswith(PREFIX)]
    if not starts:
        text = "\n".join(lines).strip()
        return text or f"unframeo exited with status {returncode}"
    tail = [line for line in lines[starts[-1] :] if not line.startswith(_SHELL_HINT)]
    tail[0] = tail[0][len(PREFIX) :]
    return "\n".join(tail)


def _json_line(text: str, what: str) -> Any:
    """The last non-blank line of the output, as JSON."""
    lines = [line for line in text.splitlines() if line.strip()]
    if not lines:
        raise UnframeoError("failed", f"unframeo {what} printed nothing")
    try:
        return json.loads(lines[-1])
    except ValueError:
        raise UnframeoError(
            "failed", f"unframeo {what} printed something unexpected"
        ) from None


def _typed(data: dict[str, Any], key: str, kind: type, what: str) -> Any:
    value = data.get(key)
    # bool is an int subclass, so it must not pass as a number.
    if type(value) is not kind:
        raise UnframeoError("failed", f"unframeo {what} gave no valid {key}")
    return value


def _id(value: Any) -> int | None:
    """A photo id as unframeo's JSON gives it: a decimal string in int64."""
    if not isinstance(value, str) or not ID_TEXT.match(value):
        return None
    number = int(value)
    return number if MIN_ID <= number <= MAX_ID else None


def _ms(value: int) -> datetime | None:
    if value <= 0:
        return None  # the frame reports no date as 0
    # A garbage date past what a datetime holds must not lose the whole list.
    try:
        return datetime.fromtimestamp(value // 1000, UTC) + timedelta(
            milliseconds=value % 1000
        )
    except (OverflowError, ValueError, OSError):
        return None


def parse_info(text: str) -> FrameInfo:
    data = _json_line(text, "info")
    if not isinstance(data, dict):
        raise UnframeoError("failed", "unframeo info printed something unexpected")
    via = _typed(data, "via", str, "info")
    local = _LOCAL.match(via)
    if local:
        reached_over, address = "local", local.group("address")
    elif via == _RELAY:
        reached_over, address = "relay", None
    else:
        raise UnframeoError("failed", f"unexpected info route {via!r}")
    # Each is left out when zero, so a limit needs both.
    max_video = None
    if "max_video_width" in data and "max_video_height" in data:
        max_video = (
            _typed(data, "max_video_width", int, "info"),
            _typed(data, "max_video_height", int, "info"),
        )
    placement = data.get("placement")
    return FrameInfo(
        frame=_typed(data, "frame", str, "info"),
        reached_over=reached_over,
        address=address,
        name=_typed(data, "name", str, "info"),
        placement=placement if isinstance(placement, str) and placement else None,
        screen=(
            _typed(data, "screen_width", int, "info"),
            _typed(data, "screen_height", int, "info"),
        ),
        may_view=_typed(data, "may_view", bool, "info"),
        may_manage=_typed(data, "may_manage", bool, "info"),
        max_video=max_video,
    )


def parse_sent(text: str) -> SendResult | None:
    try:
        data = _json_line(text, "send")
    except UnframeoError:
        return None
    if not isinstance(data, dict) or not isinstance(data.get("frame"), str):
        return None
    photo_id = _id(data.get("id"))
    if photo_id is None:
        return None
    return SendResult(id=photo_id, frame=data["frame"])


def parse_list(text: str) -> list[Photo]:
    data = _json_line(text, "list")
    if not isinstance(data, list):
        raise UnframeoError("failed", "unframeo list printed something unexpected")
    photos: list[Photo] = []
    for item in data:
        if not isinstance(item, dict):
            raise UnframeoError("failed", "unframeo list printed something unexpected")
        photo_id = _id(item.get("media_id"))
        if photo_id is None:
            raise UnframeoError("failed", "unframeo list gave no valid media_id")
        photos.append(
            Photo(
                id=photo_id,
                kind=_typed(item, "kind", str, "list"),
                taken=_ms(_typed(item, "capture_date_ms", int, "list")),
                received=_ms(_typed(item, "receive_date_ms", int, "list")),
                visible=_typed(item, "is_visible", bool, "list"),
            )
        )
    return photos


def _preview_id(name: str) -> int | None:
    m = _PREVIEW.search(name)
    if not m:
        return None
    text = m.group("id")
    return -int(text[1:]) if text.startswith("n") else int(text)


def _duration(seconds: float) -> str:
    return f"{seconds:g}s"


class Unframeo:
    """The unframeo binary, run one command at a time."""

    def __init__(
        self,
        *,
        binary: str = "unframeo",
        config_path: Path,
        network: str = "auto",
        discover_seconds: float = 2,
        timeouts: Timeouts | None = None,
    ) -> None:
        self.binary = binary
        self.config_path = Path(config_path)
        self.network = network
        self.discover_seconds = discover_seconds
        self.timeouts = timeouts or Timeouts()
        self._lock = asyncio.Lock()
        self._proc: asyncio.subprocess.Process | None = None

    @property
    def busy(self) -> bool:
        return self._lock.locked()

    # Configuration

    def read_config(self) -> dict[str, Any]:
        """What unframeo has saved, without the private key."""
        try:
            text = self.config_path.read_text()
        except FileNotFoundError:
            return {
                "paired": False,
                "frames": [],
                "default_frame": None,
                "client_name": None,
            }
        except OSError as err:
            raise UnframeoError("failed", f"cannot read the config: {err}") from err
        try:
            data = json.loads(text)
            if not isinstance(data, dict):
                raise ValueError("not an object")
            frames = data.get("frames")
            if frames is None:
                frames = {}
            if not isinstance(frames, dict):
                raise ValueError("frames is not an object")
            result = {
                "paired": True,
                "frames": [
                    {
                        "name": name,
                        "peer_id": str(f.get("peer_id", "")),
                        "paired_at": f.get("paired_at"),
                    }
                    for name, f in sorted(frames.items())
                ],
                "default_frame": data.get("default_frame") or None,
                "client_name": data.get("client_name") or None,
            }
        except (ValueError, AttributeError) as err:
            raise UnframeoError(
                "failed", f"the unframeo config is corrupt: {err}"
            ) from err
        return result

    def _require_config(self) -> None:
        if not self.config_path.exists():
            raise UnframeoError(
                "not_paired", "no frame is paired yet: pair one from the app's page"
            )

    # Commands

    async def pair(self, code: str, *, name: str | None = None) -> str:
        """Pair with the code the frame shows. Returns the frame's local name."""
        stdout = await self._run(
            "pair", [code], connect=True, timeout=self.timeouts.pair, frame=name
        )
        m = _PAIRED.search(stdout)
        if not m:
            raise UnframeoError("failed", "unframeo pair printed no frame name")
        return m.group("frame")

    async def set_name(self, name: str) -> None:
        self._require_config()
        await self._run("name", [name], connect=False, timeout=self.timeouts.local)

    async def forget(self, frame: str) -> None:
        self._require_config()
        await self._run("forget", [frame], connect=False, timeout=self.timeouts.local)

    async def info(self, frame: str | None = None, *, poll: bool = False) -> FrameInfo:
        self._require_config()
        stdout = await self._run(
            "info",
            [],
            connect=True,
            timeout=self.timeouts.info,
            frame=frame,
            poll=poll,
            extra_flags=["-json"],
        )
        return parse_info(stdout)

    async def send(
        self,
        path: Path,
        *,
        frame: str | None = None,
        caption: str | None = None,
        fit: bool = False,
        photo_id: int | None = None,
    ) -> SendResult:
        """Send one photo. `photo_id` files it under that id rather than a
        fresh one; ids must not be reused (upstream README)."""
        self._require_config()
        extra: list[str] = ["-json"]
        if photo_id is not None:
            extra += ["-id", str(photo_id)]
        if caption:
            extra += ["-caption", caption]
        if fit:
            extra.append("-fit")
        stdout = await self._run(
            "send",
            [str(path)],
            connect=True,
            timeout=self.timeouts.send,
            frame=frame,
            extra_flags=extra,
        )
        result = parse_sent(stdout)
        if result is None:
            raise UnframeoError(
                "failed", "unframeo reported success but printed no photo id"
            )
        return result

    async def delete(self, ids: list[int], frame: str | None = None) -> int:
        """Delete photos by id. Final on the frame. A missing id is
        acknowledged like a present one (step 0), so the count is only the
        number of ids sent."""
        self._require_config()
        stdout = await self._run(
            "delete",
            [str(i) for i in ids],
            connect=True,
            timeout=self.timeouts.delete,
            frame=frame,
        )
        m = _REMOVED.search(stdout)
        if not m:
            raise UnframeoError(
                "failed", "unframeo reported success but printed no Removed line"
            )
        return int(m.group("n"))

    async def list(self, frame: str | None = None) -> list[Photo]:
        """The photos on the frame. Needs the frame's permission to view."""
        self._require_config()
        stdout = await self._run(
            "list",
            [],
            connect=True,
            timeout=self.timeouts.list,
            frame=frame,
            extra_flags=["-json"],
        )
        return parse_list(stdout)

    async def hide(self, ids: list[int], frame: str | None = None) -> int:
        return await self._visibility("hide", _HID, ids, frame)

    async def show(self, ids: list[int], frame: str | None = None) -> int:
        return await self._visibility("show", _SHOWED, ids, frame)

    async def _visibility(
        self, command: str, done: re.Pattern[str], ids: list[int], frame: str | None
    ) -> int:
        self._require_config()
        stdout = await self._run(
            command,
            [str(i) for i in ids],
            connect=True,
            timeout=self.timeouts.visibility,
            frame=frame,
        )
        m = done.search(stdout)
        if not m:
            raise UnframeoError(
                "failed", f"unframeo {command} reported success but printed no count"
            )
        return int(m.group("n"))

    async def previews(
        self, ids: list[int], out_dir: Path, frame: str | None = None
    ) -> dict[int, Path]:
        """Fetch the frame's preview copies into `out_dir`, one connection for
        all. Returns the files that arrived, by id. unframeo exits non-zero
        when any photo could not be fetched, so that is only an error when
        none arrived."""
        self._require_config()
        error: UnframeoError | None = None
        try:
            await self._run(
                "get",
                [str(i) for i in ids],
                connect=True,
                timeout=self.timeouts.preview,
                frame=frame,
                extra_flags=["-size", "preview", "-out", str(out_dir)],
            )
        except UnframeoError as err:
            if err.code == "busy":
                raise  # nothing ran
            error = err
        wanted = set(ids)
        found: dict[int, Path] = {}
        for path in sorted(Path(out_dir).iterdir()):
            photo_id = _preview_id(path.name)
            if photo_id in wanted and path.is_file():
                found[photo_id] = path
        if error is not None and not found:
            raise error
        return found

    async def permission_manage(
        self,
        frame: str | None = None,
        wait: float | None = None,
        on_asked: Callable[[], None] | None = None,
    ) -> str:
        """Ask the frame to let this client manage photos. Returns "already"
        or "granted". `on_asked` is called once the prompt is on the frame.
        A Deny is never reported by the frame (step 0): it ends as
        not_approved when `wait` runs out."""
        self._require_config()

        def line(text: str) -> None:
            if on_asked and text.startswith(_ASKED):
                on_asked()

        stdout = await self._run(
            "permission",
            ["manage"],
            connect=True,
            timeout=wait if wait is not None else self.timeouts.permission,
            frame=frame,
            on_line=line,
        )
        if _ALREADY in stdout:
            return "already"
        if _GRANTED.search(stdout):
            return "granted"
        raise UnframeoError("failed", "unframeo permission printed no outcome")

    async def discover(self) -> str:
        return await self._run(
            "discover", [], connect=True, timeout=self.timeouts.discover
        )

    async def shutdown(self) -> None:
        """Stop any running command, for SIGTERM."""
        proc = self._proc
        if proc and proc.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                proc.kill()
            await proc.wait()

    # Running

    def _argv(
        self,
        command: str,
        args: list[str],
        *,
        connect: bool,
        timeout: float,
        frame: str | None,
        extra_flags: list[str],
    ) -> list[str]:
        # Go's flag package stops at the first non-flag, so every flag comes
        # before the command.
        argv = [self.binary, "-config", str(self.config_path)]
        if connect:
            argv += [
                "-net",
                self.network,
                "-discover",
                _duration(self.discover_seconds),
                "-timeout",
                _duration(timeout),
            ]
        if frame:
            argv += ["-frame", frame]
        return [*argv, *extra_flags, command, *args]

    async def _acquire(self, poll: bool) -> None:
        wait = self.timeouts.poll_lock_wait if poll else self.timeouts.user_lock_wait
        try:
            await asyncio.wait_for(self._lock.acquire(), wait)
        except TimeoutError:
            raise UnframeoError(
                "busy", "another unframeo command is still running"
            ) from None

    async def _run(
        self,
        command: str,
        args: list[str],
        *,
        connect: bool,
        timeout: float,
        frame: str | None = None,
        extra_flags: list[str] | None = None,
        poll: bool = False,
        on_line: Callable[[str], None] | None = None,
    ) -> str:
        argv = self._argv(
            command,
            args,
            connect=connect,
            timeout=timeout,
            frame=frame,
            extra_flags=extra_flags or [],
        )
        await self._acquire(poll)
        try:
            _LOGGER.debug(
                "running unframeo %s (%d argument(s) hidden)", command, len(args)
            )
            proc = await asyncio.create_subprocess_exec(
                *argv,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            self._proc = proc
            try:
                out, err = await asyncio.wait_for(
                    self._collect(proc, on_line), timeout + self.timeouts.kill_margin
                )
            except TimeoutError:
                await self._kill(proc)
                raise UnframeoError(
                    "timeout", f"unframeo {command} did not finish in time"
                ) from None
            except BaseException:
                await self._kill(proc)
                raise
            finally:
                self._proc = None
        finally:
            self._lock.release()

        stdout = out.decode(errors="replace")
        stderr = err.decode(errors="replace")
        if proc.returncode != 0:
            message = _error_message(stderr, proc.returncode or 0)
            code = classify_error(stderr)
            _LOGGER.debug("unframeo %s failed (%s): %s", command, code, message)
            raise UnframeoError(code, message)
        return stdout

    @staticmethod
    async def _collect(
        proc: asyncio.subprocess.Process, on_line: Callable[[str], None] | None
    ) -> tuple[bytes, bytes]:
        """Like communicate(), but hands each stdout line to `on_line` as it
        arrives, so a caller can react while the command is still waiting."""
        if on_line is None:
            return await proc.communicate()
        assert proc.stdout is not None and proc.stderr is not None
        err_task = asyncio.ensure_future(proc.stderr.read())
        out = bytearray()
        try:
            while raw := await proc.stdout.readline():
                out += raw
                on_line(raw.decode(errors="replace").rstrip("\n"))
            err = await err_task
        finally:
            err_task.cancel()
        await proc.wait()
        return bytes(out), err

    @staticmethod
    async def _kill(proc: asyncio.subprocess.Process) -> None:
        if proc.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                proc.kill()
        # Shielded so a second cancellation cannot leave a child behind.
        await asyncio.shield(proc.wait())
