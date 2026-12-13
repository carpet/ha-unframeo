"""Runs the unframeo CLI, one command at a time, and reads its output.

unframeo has no machine-readable output, so this parses the text it prints at
the pinned commit. Exit 0 without the expected line is treated as an error,
so a change in upstream's wording fails loudly instead of being misread.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
import contextlib
from dataclasses import dataclass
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

# The sent path is the app's own upload path, which has no spaces, so a frame
# name containing " to " is not split at the wrong place.
_SENT = re.compile(r"^Sent \S+ to (?P<frame>.+) as (?P<id>\d+)\.$", re.MULTILINE)
_PAIRED = re.compile(r"^Paired with (?P<frame>.+)\.$", re.MULTILINE)
_INFO_LINE = re.compile(r"^  (?P<key>[A-Z][a-z]+(?: [a-z]+)?) +(?P<value>.*)$")
_SIZE = re.compile(r"^(\d+) by (\d+)$")
_LOCAL = re.compile(r"^over the local network at (?P<address>\S+)$")
_REMOVED = re.compile(r"^Removed (?P<n>\d+) item\(s\) from .+\.$", re.MULTILINE)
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


def _bool(value: str) -> bool:
    if value not in ("true", "false"):
        raise UnframeoError("failed", f"unexpected info value {value!r}")
    return value == "true"


def _size(value: str) -> tuple[int, int]:
    m = _SIZE.match(value)
    if not m:
        raise UnframeoError("failed", f"unexpected info size {value!r}")
    return int(m.group(1)), int(m.group(2))


def parse_info(text: str) -> FrameInfo:
    lines = [line for line in text.splitlines() if line.strip()]
    if len(lines) < 2 or lines[0].startswith(" "):
        raise UnframeoError("failed", "unframeo info printed something unexpected")
    fields: dict[str, str] = {}
    for line in lines[1:]:
        m = _INFO_LINE.match(line)
        if m:
            fields[m.group("key")] = m.group("value").strip()
    try:
        reached = fields["Reached"]
        local = _LOCAL.match(reached)
        if local:
            reached_over, address = "local", local.group("address")
        elif reached == "over the relay":
            reached_over, address = "relay", None
        else:
            raise UnframeoError("failed", f"unexpected info route {reached!r}")
        return FrameInfo(
            frame=lines[0],
            reached_over=reached_over,
            address=address,
            name=fields["Name"],
            placement=fields.get("Placement"),
            screen=_size(fields["Screen"]),
            may_view=_bool(fields["May view"]),
            may_manage=_bool(fields["May manage"]),
            max_video=_size(fields["Max video"]) if "Max video" in fields else None,
        )
    except KeyError as err:
        raise UnframeoError(
            "failed", f"unframeo info printed no {err.args[0]} line"
        ) from None


def parse_sent(text: str) -> SendResult | None:
    m = _SENT.search(text)
    if not m:
        return None
    return SendResult(id=int(m.group("id")), frame=m.group("frame"))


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
        )
        return parse_info(stdout)

    async def send(
        self,
        path: Path,
        *,
        frame: str | None = None,
        caption: str | None = None,
        fit: bool = False,
    ) -> SendResult:
        self._require_config()
        extra: list[str] = []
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
