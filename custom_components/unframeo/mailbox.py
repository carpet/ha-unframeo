"""A small IMAP client over the standard library (PLAN.md 20.5, R3).

Blocking: run every call in the executor. The only module that talks IMAP,
so a later switch to aioimaplib stays here. TLS only, certificates verified.
"""

from __future__ import annotations

import contextlib
from dataclasses import dataclass
import imaplib
import re
import ssl

from homeassistant.util.ssl import get_default_context

TIMEOUT = 30
_SIZE = re.compile(rb"RFC822\.SIZE (\d+)")


class MailboxError(Exception):
    """The mailbox could not be reached or used."""


class MailboxAuthError(MailboxError):
    """The server refused the username or password."""


class MailboxFolderError(MailboxError):
    """The folder does not exist."""


def ssl_context() -> ssl.SSLContext:
    return get_default_context()


def _quote(text: str) -> str:
    return '"' + text.replace("\\", "\\\\").replace('"', '\\"') + '"'


@dataclass(frozen=True)
class Header:
    uid: int
    size: int
    raw: bytes


class Mailbox:
    def __init__(
        self, server: str, port: int, username: str, password: str, folder: str
    ) -> None:
        self._server = server
        self._port = port
        self._username = username
        self._password = password
        self._folder = folder
        self._client: imaplib.IMAP4_SSL | None = None
        self.uidvalidity: str | None = None

    def open(self) -> None:
        try:
            client = imaplib.IMAP4_SSL(
                self._server, self._port, ssl_context=ssl_context(), timeout=TIMEOUT
            )
        except (OSError, imaplib.IMAP4.error) as err:
            raise MailboxError(f"cannot connect: {err}") from err
        self._client = client
        try:
            client.login(self._username, self._password)
        except imaplib.IMAP4.abort as err:
            self.close()
            raise MailboxError(f"connection lost: {err}") from err
        except imaplib.IMAP4.error as err:
            self.close()
            raise MailboxAuthError(f"login refused: {err}") from err
        except OSError as err:
            self.close()
            raise MailboxError(f"connection lost: {err}") from err
        typ, _ = self._call(client.select, _quote(self._folder))
        if typ != "OK":
            self.close()
            raise MailboxFolderError(f"no folder {self._folder}")
        _, values = client.response("UIDVALIDITY")
        if values and values[0]:
            self.uidvalidity = values[0].decode()

    def _call(self, method, *args):
        try:
            return method(*args)
        except (imaplib.IMAP4.error, OSError) as err:
            raise MailboxError(str(err)) from err

    def _uid(self, *args: str) -> tuple[str, list]:
        assert self._client is not None
        return self._call(self._client.uid, *args)

    def _search(self, criterion: str) -> list[int]:
        typ, data = self._uid("SEARCH", criterion)
        if typ != "OK":
            raise MailboxError(f"search failed: {data}")
        return sorted(int(u) for u in (data[0] or b"").split())

    def unseen(self) -> list[int]:
        """Uids of the unread emails, oldest first."""
        return self._search("UNSEEN")

    def newest(self) -> int | None:
        uids = self._search("ALL")
        return uids[-1] if uids else None

    def _literal(self, uid: int, what: str) -> tuple[bytes, bytes]:
        typ, data = self._uid("FETCH", str(uid), what)
        if typ != "OK":
            raise MailboxError(f"fetch failed: {data}")
        for item in data:
            if isinstance(item, tuple):
                return item[0], item[1]
        raise MailboxError(f"email {uid} is gone")

    def header(self, uid: int) -> Header:
        """The headers and size, without marking the email read."""
        meta, raw = self._literal(uid, "(RFC822.SIZE BODY.PEEK[HEADER])")
        size = _SIZE.search(meta)
        return Header(uid, int(size.group(1)) if size else len(raw), raw)

    def body(self, uid: int) -> bytes:
        """The whole email, without marking it read."""
        return self._literal(uid, "(BODY.PEEK[])")[1]

    def mark_seen(self, uid: int) -> None:
        typ, data = self._uid("STORE", str(uid), "+FLAGS", "(\\Seen)")
        if typ != "OK":
            raise MailboxError(f"could not mark email {uid} read: {data}")

    def move(self, uid: int, folder: str) -> None:
        typ, data = self._uid("MOVE", str(uid), _quote(folder))
        if typ != "OK":
            raise MailboxError(f"could not move email {uid} to {folder}: {data}")

    def close(self) -> None:
        client, self._client = self._client, None
        if client is None:
            return
        with contextlib.suppress(imaplib.IMAP4.error, OSError):
            client.logout()
