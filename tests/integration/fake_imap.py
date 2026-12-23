"""A fake IMAP server over TLS for the email tests (PLAN.md 20.6, R4).

Speaks only what custom_components/unframeo/mailbox.py uses: CAPABILITY,
LOGIN, SELECT, UID SEARCH UNSEEN and ALL, UID FETCH (RFC822.SIZE BODY.PEEK[HEADER])
and (BODY.PEEK[]), UID STORE +FLAGS (\\Seen), UID MOVE, NOOP and LOGOUT. It
records what it was asked for, so tests can tell a body was never fetched.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
import datetime
import ipaddress
import re
import ssl
import tempfile

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

USERNAME = "frame@example.com"
PASSWORD = "app password 1"


@dataclass
class Message:
    uid: int
    raw: bytes
    flags: set[str] = field(default_factory=set)
    folder: str = "INBOX"
    # Reported as RFC822.SIZE instead of len(raw), to fake a huge email.
    size: int | None = None

    @property
    def header(self) -> bytes:
        head, _, _ = self.raw.partition(b"\r\n\r\n")
        return head + b"\r\n\r\n"


def _certificate() -> tuple[bytes, bytes]:
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "localhost")])
    now = datetime.datetime.now(datetime.UTC)
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(days=1))
        .not_valid_after(now + datetime.timedelta(days=1))
        .add_extension(
            x509.SubjectAlternativeName(
                [
                    x509.DNSName("localhost"),
                    x509.IPAddress(ipaddress.ip_address("127.0.0.1")),
                ]
            ),
            critical=False,
        )
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), True)
        .sign(key, hashes.SHA256())
    )
    cert_pem = cert.public_bytes(serialization.Encoding.PEM)
    key_pem = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )
    return cert_pem, key_pem


def _args(text: str) -> list[str]:
    """Space-separated arguments; quoted strings and parenthesised groups
    are kept whole (quotes removed, backslash escapes undone)."""
    out: list[str] = []
    i = 0
    while i < len(text):
        c = text[i]
        if c == " ":
            i += 1
        elif c == '"':
            j, buf = i + 1, []
            while text[j] != '"':
                if text[j] == "\\":
                    j += 1
                buf.append(text[j])
                j += 1
            out.append("".join(buf))
            i = j + 1
        elif c == "(":
            depth, j = 0, i
            while True:
                depth += {"(": 1, ")": -1}.get(text[j], 0)
                if depth == 0:
                    break
                j += 1
            out.append(text[i : j + 1])
            i = j + 1
        else:
            j = text.find(" ", i)
            j = len(text) if j < 0 else j
            out.append(text[i:j])
            i = j
    return out


@dataclass
class FakeImap:
    messages: list[Message] = field(default_factory=list)
    folders: set[str] = field(default_factory=lambda: {"INBOX", "Done"})
    password: str = PASSWORD
    uidvalidity: int = 7
    # When True, UID STORE answers NO.
    fail_store: bool = False
    # Every command received (tag removed), and the uids whose body was fetched.
    commands: list[str] = field(default_factory=list)
    body_fetches: list[int] = field(default_factory=list)
    logins: int = 0
    host: str = "127.0.0.1"
    port: int = 0
    client_context: ssl.SSLContext | None = None
    _server: asyncio.Server | None = None
    _next_uid: int = 1

    def add(self, raw: bytes, *, size: int | None = None, seen: bool = False) -> int:
        uid = self._next_uid
        self._next_uid += 1
        flags = {"\\Seen"} if seen else set()
        self.messages.append(Message(uid, raw, flags, size=size))
        return uid

    def message(self, uid: int) -> Message:
        return next(m for m in self.messages if m.uid == uid)

    def seen(self, uid: int) -> bool:
        return "\\Seen" in self.message(uid).flags

    async def start(self) -> None:
        cert_pem, key_pem = _certificate()
        with (
            tempfile.NamedTemporaryFile(suffix=".pem") as cert_file,
            tempfile.NamedTemporaryFile(suffix=".pem") as key_file,
        ):
            cert_file.write(cert_pem)
            cert_file.flush()
            key_file.write(key_pem)
            key_file.flush()
            server_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            server_ctx.load_cert_chain(cert_file.name, key_file.name)
        self.client_context = ssl.create_default_context(cadata=cert_pem.decode())
        self._server = await asyncio.start_server(
            self._handle, self.host, 0, ssl=server_ctx
        )
        self.port = self._server.sockets[0].getsockname()[1]

    async def stop(self) -> None:
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()

    async def _handle(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        selected: str | None = None

        def send(line: str | bytes) -> None:
            writer.write(line if isinstance(line, bytes) else line.encode() + b"\r\n")

        send("* OK [CAPABILITY IMAP4rev1 MOVE UIDPLUS] fake ready")
        try:
            while line := await reader.readline():
                text = line.decode().rstrip("\r\n")
                tag, _, rest = text.partition(" ")
                self.commands.append(rest)
                word, _, tail = rest.partition(" ")
                word = word.upper()
                if word == "CAPABILITY":
                    send("* CAPABILITY IMAP4rev1 MOVE UIDPLUS")
                    send(f"{tag} OK done")
                elif word == "NOOP":
                    send(f"{tag} OK done")
                elif word == "LOGIN":
                    user, password = _args(tail)
                    self.logins += 1
                    if user == USERNAME and password == self.password:
                        send(f"{tag} OK logged in")
                    else:
                        send(f"{tag} NO [AUTHENTICATIONFAILED] Invalid credentials")
                elif word in ("SELECT", "EXAMINE"):
                    (folder,) = _args(tail)
                    if folder not in self.folders:
                        send(f"{tag} NO no such folder")
                        continue
                    selected = folder
                    count = sum(1 for m in self.messages if m.folder == folder)
                    send(f"* {count} EXISTS")
                    send(f"* OK [UIDVALIDITY {self.uidvalidity}] ok")
                    send(f"{tag} OK [READ-WRITE] selected")
                elif word == "LOGOUT":
                    send("* BYE bye")
                    send(f"{tag} OK done")
                    await writer.drain()
                    break
                elif word == "UID":
                    self._uid(tag, tail, selected, send)
                else:
                    send(f"{tag} BAD unknown command")
                await writer.drain()
        except (ConnectionError, ssl.SSLError):
            pass
        finally:
            writer.close()

    def _in_folder(self, selected: str | None) -> list[Message]:
        return [m for m in self.messages if m.folder == selected]

    def _uid(self, tag: str, tail: str, selected: str | None, send) -> None:
        word, _, rest = tail.partition(" ")
        word = word.upper()
        box = self._in_folder(selected)
        if word == "SEARCH":
            assert rest.upper() in ("UNSEEN", "ALL"), rest
            unseen_only = rest.upper() == "UNSEEN"
            uids = [
                str(m.uid) for m in box if not (unseen_only and "\\Seen" in m.flags)
            ]
            send("* SEARCH" + "".join(f" {u}" for u in uids))
            send(f"{tag} OK done")
            return
        args = _args(rest)
        uid = int(args[0])
        found = [m for m in box if m.uid == uid]
        if not found:
            send(f"{tag} OK nothing")
            return
        msg = found[0]
        seq = box.index(msg) + 1
        if word == "FETCH":
            what = args[1].upper()
            if re.fullmatch(r"\(RFC822\.SIZE BODY\.PEEK\[HEADER\]\)", what):
                size = len(msg.raw) if msg.size is None else msg.size
                head = msg.header
                send(
                    f"* {seq} FETCH (UID {uid} RFC822.SIZE {size} "
                    f"BODY[HEADER] {{{len(head)}}}".encode()
                    + b"\r\n"
                    + head
                    + b")\r\n"
                )
            elif what == "(BODY.PEEK[])":
                self.body_fetches.append(uid)
                send(
                    f"* {seq} FETCH (UID {uid} BODY[] {{{len(msg.raw)}}}".encode()
                    + b"\r\n"
                    + msg.raw
                    + b")\r\n"
                )
            else:
                send(f"{tag} BAD fetch {what}")
                return
            send(f"{tag} OK done")
        elif word == "STORE":
            if self.fail_store:
                send(f"{tag} NO store failed")
                return
            assert args[1].upper() == "+FLAGS", args
            msg.flags.add("\\Seen")
            send(f"* {seq} FETCH (UID {uid} FLAGS (\\Seen))")
            send(f"{tag} OK done")
        elif word == "MOVE":
            (folder,) = args[1:]
            if folder not in self.folders:
                send(f"{tag} NO no such folder")
                return
            msg.folder = folder
            send(f"{tag} OK moved")
        else:
            send(f"{tag} BAD uid {word}")
