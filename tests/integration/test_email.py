"""Tests for sending pictures by email (PLAN.md 20). Written before the code.

A fake IMAP server (fake_imap.py) stands in for the mailbox; the fake app
records each send.
"""

from __future__ import annotations

import base64
from collections.abc import AsyncGenerator
from datetime import timedelta
from email import message_from_bytes, policy
from email.message import EmailMessage
from email.utils import format_datetime, make_msgid
import json
import logging
import re
from typing import Any
from unittest.mock import patch

from conftest import (
    INSTANCE_ID,
    PEER_ID,
    PHOTO_ID,
    TOKEN,
    FakeApp,
    error,
    photo,
    status_body,
)
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
import dkim
import dns.resolver
from fake_imap import PASSWORD, USERNAME, FakeImap
from freezegun.api import FrozenDateTimeFactory
from homeassistant.config_entries import ConfigSubentryDataWithId
from homeassistant.const import STATE_OFF, STATE_ON
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import device_registry as dr, issue_registry as ir
from homeassistant.util import dt as dt_util
import pytest
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_capture_events,
)

from custom_components.unframeo.const import CONF_TOKEN, CONF_URL, DOMAIN
from custom_components.unframeo.diagnostics import (
    async_get_config_entry_diagnostics,
)
from custom_components.unframeo.dkim_check import (
    DnsUnavailable,
    lookup as real_lookup,
    signed_by,
)
from custom_components.unframeo.email_check import clean_caption
from custom_components.unframeo.mailbox import Header

SUBENTRY_ID = "01JMAILBOX0000000000000001"
SENDER = "sam@example.org"
LAST_EMAIL = "sensor.frame_example_com_last_email"
MAILBOX_REACHABLE = "binary_sensor.frame_example_com_mailbox_reachable"
EVENT = "unframeo_email"
JPEG = b"\xff\xd8\xff\xe0\x00\x10JFIF\x00" + bytes(2000)
PNG = b"\x89PNG\r\n\x1a\n" + bytes(2000)
_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
KEY = _KEY.private_bytes(
    serialization.Encoding.PEM,
    serialization.PrivateFormat.TraditionalOpenSSL,
    serialization.NoEncryption(),
)
PUBLIC = b"v=DKIM1; k=rsa; p=" + base64.b64encode(
    _KEY.public_key().public_bytes(
        serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo
    )
)
# As Gmail signs: listed twice, so a second one breaks the signature.
SIGNED = [
    name
    for name in (b"from", b"to", b"subject", b"date", b"message-id", b"content-type")
    for _ in range(2)
] + [b"cc", b"mime-version"]
# Each header once, as others may sign: one more on top goes unnoticed.
SIGNED_ONCE = [b"from", b"to", b"subject", b"date", b"message-id", b"content-type"]


def signed(
    raw: bytes, headers: list[bytes] = SIGNED, *, domain: str = "example.org", **kw: Any
) -> bytes:
    return (
        dkim.sign(raw, b"s1", domain.encode(), KEY, include_headers=headers, **kw) + raw
    )


def lookup(name: bytes, timeout: float = 5) -> bytes | None:
    """The DNS every test sees: one key, for every domain with selector s1."""
    return PUBLIC if name.startswith(b"s1._domainkey.") else None


def email(
    *,
    sender: str | None = f"Sam <{SENDER}>",
    raw_sender: bytes | None = None,
    to: str | None = USERNAME,
    cc: str | None = None,
    subject: str = "Christmas",
    pictures: list[tuple[str, bytes]] | None = None,
    sign: bool = True,
    inline: list[tuple[str, bytes]] | None = None,
    others: list[tuple[str, str, str, bytes]] | None = None,
) -> bytes:
    """An email as a provider would store it, signed by the sender's domain
    unless `sign` is False. `raw_sender` is the exact From value."""
    msg = EmailMessage()
    if sender is not None:
        msg["From"] = "RAW" if raw_sender is not None else sender
    if to is not None:
        msg["To"] = to
    if cc is not None:
        msg["Cc"] = cc
    msg["Subject"] = subject
    msg["Message-ID"] = make_msgid(domain="example.org")
    msg["Date"] = format_datetime(dt_util.utcnow())
    msg.set_content("Some photos for the frame.")
    for name, data in inline or []:
        msg.add_attachment(
            data, maintype="image", subtype="png", filename=name, disposition="inline"
        )
    for name, data in [("a.jpg", JPEG)] if pictures is None else pictures:
        msg.add_attachment(data, maintype="image", subtype="jpeg", filename=name)
    for name, maintype, subtype, data in others or []:
        msg.add_attachment(data, maintype=maintype, subtype=subtype, filename=name)
    raw = msg.as_bytes(policy=policy.SMTP)
    if raw_sender is not None:
        raw = raw.replace(b"From: RAW", b"From: " + raw_sender)
    return signed(raw) if sign else raw


def mailbox_data(imap: FakeImap, **overrides: Any) -> dict[str, Any]:
    return {
        "server": imap.host,
        "port": imap.port,
        "username": USERNAME,
        "password": PASSWORD,
        "folder": "INBOX",
        "allowed_senders": [SENDER],
        "frame_addresses": [USERNAME],
        "caption_from_subject": True,
        "move_to": "",
        "check_interval": 5,
        "daily_cap": 50,
        "frame": PEER_ID,
        **overrides,
    }


def subentry(
    data: dict[str, Any], subentry_id: str = SUBENTRY_ID
) -> ConfigSubentryDataWithId:
    return ConfigSubentryDataWithId(
        data=data,
        subentry_id=subentry_id,
        subentry_type="mailbox",
        title=USERNAME,
        unique_id=f"{data['server']}:{data['username']}:{data['folder']}".lower(),
    )


@pytest.fixture
async def imap(socket_enabled: None) -> AsyncGenerator[FakeImap]:
    fake = FakeImap()
    await fake.start()
    with (
        patch(
            "custom_components.unframeo.mailbox.ssl_context",
            return_value=fake.client_context,
        ),
        patch("custom_components.unframeo.dkim_check.lookup", lookup),
    ):
        yield fake
    await fake.stop()


@pytest.fixture
def app(fake_app: FakeApp) -> FakeApp:
    fake_app.status = status_body(version="0.3.0", may_manage=True)
    return fake_app


def make_entry(fake_app: FakeApp, *subentries: ConfigSubentryDataWithId):
    return MockConfigEntry(
        domain=DOMAIN,
        title="Frameo",
        unique_id=INSTANCE_ID,
        data={CONF_URL: fake_app.url, CONF_TOKEN: TOKEN},
        subentries_data=list(subentries),
    )


async def _setup(
    hass: HomeAssistant, fake_app: FakeApp, imap: FakeImap, **overrides: Any
) -> MockConfigEntry:
    """Set up with one mailbox; the first check runs during setup's
    background work."""
    entry = make_entry(fake_app, subentry(mailbox_data(imap, **overrides)))
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    return entry


async def _check(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    await entry.runtime_data.mailboxes[SUBENTRY_ID].async_refresh()
    await hass.async_block_till_done(wait_background_tasks=True)


def _captions(fake_app: FakeApp) -> list[str | None]:
    return [u.fields.get("caption") for u in fake_app.uploads]


def _device_id(hass: HomeAssistant, entry: MockConfigEntry) -> str:
    device = dr.async_get(hass).async_get_device_by_identifier(
        (DOMAIN, PEER_ID), entry.entry_id
    )
    assert device is not None
    return device.id


# 1. The normal case


async def test_pictures_from_an_allowed_sender_are_sent(
    hass: HomeAssistant, app: FakeApp, imap: FakeImap
) -> None:
    uid = imap.add(email(pictures=[("a.jpg", JPEG), ("b.png", PNG)]))
    events = async_capture_events(hass, EVENT)
    entry = await _setup(hass, app, imap)
    assert [u.filename for u in app.uploads] == ["a.jpg", "b.png"]
    assert _captions(app) == ["Christmas", "Christmas"]
    assert all(u.fields.get("frame") == "frame1" for u in app.uploads)
    assert imap.seen(uid)
    assert len(events) == 1
    assert events[0].data == {
        "mailbox": USERNAME,
        "frame": _device_id(hass, entry),
        "sender": SENDER,
        "subject": "Christmas",
        "sent": [PHOTO_ID, PHOTO_ID + 1],
        "refused": [],
    }
    state = hass.states.get(LAST_EMAIL)
    assert state.state not in ("unknown", "unavailable")
    assert state.attributes["sent"] == 2
    assert state.attributes["refused"] == 0
    assert SENDER not in json.dumps(dict(state.attributes))
    assert "Christmas" not in json.dumps(dict(state.attributes))
    assert hass.states.get(MAILBOX_REACHABLE).state == STATE_ON


async def test_move_to_a_folder_when_done(
    hass: HomeAssistant, app: FakeApp, imap: FakeImap
) -> None:
    uid = imap.add(email())
    await _setup(hass, app, imap, move_to="Done")
    assert len(app.uploads) == 1
    assert imap.message(uid).folder == "Done"
    assert imap.seen(uid)


async def test_no_caption_when_the_option_is_off(
    hass: HomeAssistant, app: FakeApp, imap: FakeImap
) -> None:
    imap.add(email())
    await _setup(hass, app, imap, caption_from_subject=False)
    assert _captions(app) == [None]


# 2, 19. Who may send


# 4, 13. What is sent


async def test_only_pictures_are_sent(
    hass: HomeAssistant, app: FakeApp, imap: FakeImap
) -> None:
    uid = imap.add(
        email(
            pictures=[("a.jpg", JPEG), ("notes.jpg", b"just some text\n" * 50)],
            others=[
                ("doc.pdf", "application", "pdf", b"%PDF-1.4\n" + bytes(500)),
                ("clip.mp4", "video", "mp4", b"\x00\x00\x00\x18ftypisom" + bytes(500)),
            ],
        )
    )
    events = async_capture_events(hass, EVENT)
    await _setup(hass, app, imap)
    assert [u.filename for u in app.uploads] == ["a.jpg"]
    assert imap.seen(uid)
    assert events[0].data["refused"] == [
        {"filename": "notes.jpg", "reason": "not_a_picture"},
        {"filename": "doc.pdf", "reason": "not_a_picture"},
        {"filename": "clip.mp4", "reason": "not_a_picture"},
    ]


async def test_a_huge_email_is_refused_unread(
    hass: HomeAssistant, app: FakeApp, imap: FakeImap
) -> None:
    uid = imap.add(email(), size=41 * 1024 * 1024)
    events = async_capture_events(hass, EVENT)
    await _setup(hass, app, imap)
    assert app.uploads == []
    assert imap.body_fetches == []
    assert not imap.seen(uid)
    assert events[0].data["refused"] == [{"filename": None, "reason": "too_big"}]


async def test_a_picture_over_the_cap_is_refused(
    hass: HomeAssistant, app: FakeApp, imap: FakeImap
) -> None:
    imap.add(email(pictures=[("big.jpg", JPEG + bytes(3000)), ("a.jpg", JPEG)]))
    events = async_capture_events(hass, EVENT)
    with patch("custom_components.unframeo.email_check.MAX_PICTURE_BYTES", 4000):
        await _setup(hass, app, imap)
    assert [u.filename for u in app.uploads] == ["a.jpg"]
    assert events[0].data["refused"] == [{"filename": "big.jpg", "reason": "too_big"}]


async def test_inline_images_are_ignored(
    hass: HomeAssistant, app: FakeApp, imap: FakeImap
) -> None:
    imap.add(email(inline=[("logo.png", PNG)], pictures=[("a.jpg", JPEG)]))
    events = async_capture_events(hass, EVENT)
    await _setup(hass, app, imap)
    assert [u.filename for u in app.uploads] == ["a.jpg"]
    assert events[0].data["refused"] == []


# 5. Caps


async def test_daily_cap_defers_the_rest(
    hass: HomeAssistant, app: FakeApp, imap: FakeImap, freezer: FrozenDateTimeFactory
) -> None:
    uid = imap.add(email(pictures=[("a.jpg", JPEG), ("b.jpg", JPEG), ("c.jpg", JPEG)]))
    events = async_capture_events(hass, EVENT)
    entry = await _setup(hass, app, imap, daily_cap=2)
    assert [u.filename for u in app.uploads] == ["a.jpg", "b.jpg"]
    assert not imap.seen(uid)
    assert events == []
    await _check(hass, entry)
    assert len(app.uploads) == 2
    freezer.tick(timedelta(hours=24, minutes=1))
    await _check(hass, entry)
    assert [u.filename for u in app.uploads] == ["a.jpg", "b.jpg", "c.jpg"]
    assert imap.seen(uid)
    assert events[0].data["sent"] == [PHOTO_ID, PHOTO_ID + 1, PHOTO_ID + 2]


async def test_at_most_so_many_pictures_per_email(
    hass: HomeAssistant, app: FakeApp, imap: FakeImap
) -> None:
    imap.add(email(pictures=[("a.jpg", JPEG), ("b.jpg", JPEG), ("c.jpg", JPEG)]))
    events = async_capture_events(hass, EVENT)
    with patch("custom_components.unframeo.email_check.MAX_PER_EMAIL", 2):
        await _setup(hass, app, imap)
    assert [u.filename for u in app.uploads] == ["a.jpg", "b.jpg"]
    assert events[0].data["refused"] == [{"filename": "c.jpg", "reason": "too_many"}]


# 6, 15. The frame or the app cannot take it now


async def test_unreachable_frame_leaves_the_email_for_later(
    hass: HomeAssistant, app: FakeApp, imap: FakeImap
) -> None:
    uid = imap.add(email())
    app.send_errors = [error("unreachable", 504)]
    entry = await _setup(hass, app, imap)
    assert not imap.seen(uid)
    await _check(hass, entry)
    assert imap.seen(uid)
    assert app.sent_count == 1


async def test_unreachable_for_a_day_gives_up(
    hass: HomeAssistant, app: FakeApp, imap: FakeImap, freezer: FrozenDateTimeFactory
) -> None:
    uid = imap.add(email())
    app.send_errors = [error("unreachable", 504) for _ in range(10)]
    events = async_capture_events(hass, EVENT)
    entry = await _setup(hass, app, imap)
    freezer.tick(timedelta(hours=12))
    await _check(hass, entry)
    assert not imap.seen(uid)
    assert events == []
    freezer.tick(timedelta(hours=12, minutes=1))
    await _check(hass, entry)
    assert imap.seen(uid)
    assert events[0].data["refused"] == [
        {"filename": "a.jpg", "reason": "frame_unreachable"}
    ]
    assert app.sent_count == 0


async def test_busy_app_is_not_held_against_the_picture(
    hass: HomeAssistant, app: FakeApp, imap: FakeImap
) -> None:
    uid = imap.add(email())
    # api.py retries a busy send once, so two per check; four busy checks
    # would use up a picture's tries if busy counted.
    app.send_errors = [error("busy", 503, retry_after=0) for _ in range(8)]
    events = async_capture_events(hass, EVENT)
    entry = await _setup(hass, app, imap)
    for _ in range(3):
        await _check(hass, entry)
    assert app.sent_count == 0
    assert not imap.seen(uid)
    await _check(hass, entry)
    assert app.sent_count == 1
    assert imap.seen(uid)
    assert events[0].data["refused"] == []


async def test_a_failing_picture_is_refused_after_three_retries(
    hass: HomeAssistant, app: FakeApp, imap: FakeImap
) -> None:
    uid = imap.add(email(pictures=[("a.jpg", JPEG), ("b.jpg", JPEG)]))
    # a.jpg fails every time; b.jpg goes through at the first check.
    app.send_errors = [error("failed", 500)]
    events = async_capture_events(hass, EVENT)
    entry = await _setup(hass, app, imap)
    assert [u.filename for u in app.uploads] == ["a.jpg", "b.jpg"]
    for _ in range(3):
        app.send_errors = [error("failed", 500)]
        await _check(hass, entry)
    assert imap.seen(uid)
    assert events[0].data["sent"] == [PHOTO_ID]
    assert events[0].data["refused"] == [{"filename": "a.jpg", "reason": "send_failed"}]


async def test_the_app_down_skips_the_check(
    hass: HomeAssistant, app: FakeApp, imap: FakeImap
) -> None:
    entry = await _setup(hass, app, imap)
    logins = imap.logins
    assert app.server is not None
    await app.server.close()
    await entry.runtime_data.status.async_refresh()
    imap.add(email())
    await _check(hass, entry)
    assert imap.logins == logins


# 7, 8. Exactly once


async def test_a_restart_resumes_after_the_last_picture_sent(
    hass: HomeAssistant, app: FakeApp, imap: FakeImap
) -> None:
    uid = imap.add(email(pictures=[("a.jpg", JPEG), ("b.jpg", JPEG), ("c.jpg", JPEG)]))
    # The second send finds the frame off: the check stops after a.jpg.
    app.send_errors = [None, error("unreachable", 504)]
    entry = await _setup(hass, app, imap)
    assert app.sent_count == 1
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    # b.jpg was tried before the restart and refused by the frame.
    assert [u.filename for u in app.uploads] == ["a.jpg", "b.jpg", "b.jpg", "c.jpg"]
    assert app.sent_count == 3
    assert imap.seen(uid)


async def test_a_failed_mark_does_not_send_again(
    hass: HomeAssistant, app: FakeApp, imap: FakeImap
) -> None:
    uid = imap.add(email())
    imap.fail_store = True
    events = async_capture_events(hass, EVENT)
    entry = await _setup(hass, app, imap)
    assert app.sent_count == 1
    await _check(hass, entry)
    assert app.sent_count == 1
    assert len(events) == 1
    imap.fail_store = False
    await _check(hass, entry)
    assert imap.seen(uid)
    assert app.sent_count == 1


# 9. Login


async def test_wrong_password_raises_an_issue_until_reconfigured(
    hass: HomeAssistant, app: FakeApp, imap: FakeImap
) -> None:
    imap.password = "something else"
    entry = await _setup(hass, app, imap)
    issues = ir.async_get(hass)
    assert issues.async_get_issue(DOMAIN, f"mailbox_login_{SUBENTRY_ID}") is not None
    assert hass.states.get(MAILBOX_REACHABLE).state == STATE_OFF
    imap.password = PASSWORD
    imap.add(email())
    result = await hass.config_entries.subentries.async_init(
        (entry.entry_id, "mailbox"),
        context={"source": "reconfigure", "subentry_id": SUBENTRY_ID},
    )
    assert result["type"] is FlowResultType.FORM
    result = await hass.config_entries.subentries.async_configure(
        result["flow_id"], {**mailbox_data(imap, password=PASSWORD)}
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reconfigure_successful"
    await hass.async_block_till_done(wait_background_tasks=True)
    assert issues.async_get_issue(DOMAIN, f"mailbox_login_{SUBENTRY_ID}") is None
    assert hass.states.get(MAILBOX_REACHABLE).state == STATE_ON
    assert app.sent_count == 1


async def test_a_blank_password_keeps_the_old_one(
    hass: HomeAssistant, app: FakeApp, imap: FakeImap
) -> None:
    entry = await _setup(hass, app, imap)
    result = await hass.config_entries.subentries.async_init(
        (entry.entry_id, "mailbox"),
        context={"source": "reconfigure", "subentry_id": SUBENTRY_ID},
    )
    result = await hass.config_entries.subentries.async_configure(
        result["flow_id"], {**mailbox_data(imap, password="", daily_cap=10)}
    )
    assert result["reason"] == "reconfigure_successful"
    data = entry.subentries[SUBENTRY_ID].data
    assert data["password"] == PASSWORD
    assert data["daily_cap"] == 10


# 10. Several emails


async def test_several_emails_are_all_handled_oldest_first(
    hass: HomeAssistant, app: FakeApp, imap: FakeImap
) -> None:
    uids = [imap.add(email(subject=s)) for s in ("One", "Two", "Three")]
    await _setup(hass, app, imap)
    assert _captions(app) == ["One", "Two", "Three"]
    assert all(imap.seen(u) for u in uids)


# 11. Diagnostics


async def test_diagnostics_hold_no_mailbox_secrets(
    hass: HomeAssistant, app: FakeApp, imap: FakeImap
) -> None:
    entry = await _setup(hass, app, imap)
    diag = await async_get_config_entry_diagnostics(hass, entry)
    text = json.dumps(diag)
    for secret in (PASSWORD, USERNAME, SENDER, imap.host):
        assert secret not in text
    assert diag["mailboxes"] == [
        {
            "allowed_senders": 1,
            "frame_addresses": 1,
            "reachable": True,
        }
    ]


# 12. Sent history


async def test_emailed_photos_are_kept_from_delete_sent_unless_asked(
    hass: HomeAssistant, app: FakeApp, imap: FakeImap, freezer: FrozenDateTimeFactory
) -> None:
    imap.add(email())
    entry = await _setup(hass, app, imap)
    emailed = PHOTO_ID
    history = entry.runtime_data.history
    # One sent by an action, as before 0.4.0 but with a source.
    await history.async_record(PEER_ID, 42, dt_util.utcnow(), None)
    # An entry written before 0.4.0 has no source.
    history._data[PEER_ID].append(
        {"id": 43, "sent": dt_util.utcnow().isoformat(), "slot": None}
    )
    app.photos = [photo(i) for i in (emailed, 42, 43)]
    freezer.tick(timedelta(days=2))

    async def delete_sent(**data: Any) -> dict[str, Any]:
        return await hass.services.async_call(
            DOMAIN, "delete_sent", data, blocking=True, return_response=True
        )

    assert (await delete_sent(older_than={"hours": 1}))["deleted"] == 2
    assert sorted(app.deleted_ids()) == [42, 43]
    assert (await delete_sent(source="email"))["deleted"] == 1
    assert app.deleted_ids()[-1] == emailed


async def test_delete_sent_all_sources(
    hass: HomeAssistant, app: FakeApp, imap: FakeImap
) -> None:
    imap.add(email())
    entry = await _setup(hass, app, imap)
    await entry.runtime_data.history.async_record(PEER_ID, 42, dt_util.utcnow(), None)
    app.photos = [photo(i) for i in (PHOTO_ID, 42)]
    response = await hass.services.async_call(
        DOMAIN, "delete_sent", {"source": "all"}, blocking=True, return_response=True
    )
    assert response["deleted"] == 2


# 14. Adding a mailbox


async def _add_flow(hass: HomeAssistant, entry: MockConfigEntry) -> dict[str, Any]:
    return await hass.config_entries.subentries.async_init(
        (entry.entry_id, "mailbox"), context={"source": "user"}
    )


def _connection(imap: FakeImap, **overrides: Any) -> dict[str, Any]:
    return {
        "server": imap.host,
        "port": imap.port,
        "username": USERNAME,
        "password": PASSWORD,
        "folder": "INBOX",
        "frame": PEER_ID,
        "allowed_senders": [SENDER],
        **overrides,
    }


@pytest.mark.parametrize(
    ("overrides", "error_key"),
    [
        ({"password": "wrong"}, "invalid_auth"),
        ({"folder": "Nope"}, "bad_folder"),
        ({"port": 1}, "cannot_connect"),
        ({"allowed_senders": ["not an address"]}, "bad_senders"),
        ({"frame_addresses": ["not an address"]}, "bad_addresses"),
        ({"username": "sam", "frame_addresses": []}, "address_required"),
    ],
)
async def test_adding_a_mailbox_errors(
    hass: HomeAssistant,
    app: FakeApp,
    imap: FakeImap,
    overrides: dict[str, Any],
    error_key: str,
) -> None:
    entry = make_entry(app)
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    result = await _add_flow(hass, entry)
    result = await hass.config_entries.subentries.async_configure(
        result["flow_id"], _connection(imap, **overrides)
    )
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": error_key}


# 16. Pruning


async def test_old_records_are_pruned(
    hass: HomeAssistant, app: FakeApp, imap: FakeImap, hass_storage: dict[str, Any]
) -> None:
    entry = make_entry(app, subentry(mailbox_data(imap)))
    now = dt_util.utcnow()
    hass_storage[f"{DOMAIN}.{entry.entry_id}.mailbox.{SUBENTRY_ID}"] = {
        "version": 1,
        "key": f"{DOMAIN}.{entry.entry_id}.mailbox.{SUBENTRY_ID}",
        "data": {
            "emails": {
                "<old@example.org>": {
                    "first_seen": (now - timedelta(days=91)).isoformat(),
                    "done": True,
                    "sent": {},
                    "tries": {},
                    "unreachable_since": None,
                },
                "<new@example.org>": {
                    "first_seen": (now - timedelta(days=89)).isoformat(),
                    "done": True,
                    "sent": {},
                    "tries": {},
                    "unreachable_since": None,
                },
            },
            "sends": [],
        },
    }
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    store = entry.runtime_data.mailboxes[SUBENTRY_ID].store
    assert set(store.data["emails"]) == {"<new@example.org>"}


# 17. Captions


@pytest.mark.parametrize(
    ("subject", "caption"),
    [
        ("Christmas", "Christmas"),
        ("Fwd: Re: Christmas", "Christmas"),
        ("RE: fw: FWD:  Beach day ", "Beach day"),
        ("", None),
        ("Re:", None),
        ("   ", None),
        ("Re: Rebecca's party", "Rebecca's party"),
        ("word " * 40, ("word " * 19).strip() + " …"),
    ],
)
def test_clean_caption(subject: str, caption: str | None) -> None:
    result = clean_caption(subject)
    assert result == caption
    assert result is None or len(result) <= 100


# 18. Two mailboxes


async def test_two_mailboxes_on_two_frames(
    hass: HomeAssistant, app: FakeApp, imap: FakeImap
) -> None:
    app.status = status_body(["frame1", "hall"], version="0.3.0", may_manage=True)
    imap.folders.add("Hall")
    imap.add(email(subject="Kitchen photo"))
    hall_uid = imap.add(email(subject="Hall photo"))
    imap.message(hall_uid).folder = "Hall"
    second = "01JMAILBOX0000000000000002"
    entry = make_entry(
        app,
        subentry(mailbox_data(imap, daily_cap=1)),
        subentry(
            mailbox_data(imap, folder="Hall", frame="hall-peer", daily_cap=1), second
        ),
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    sent = {u.fields.get("caption"): u.fields.get("frame") for u in app.uploads}
    assert sent == {"Kitchen photo": "frame1", "Hall photo": "hall"}
    stores = {k: m.store for k, m in entry.runtime_data.mailboxes.items()}
    assert len(stores[SUBENTRY_ID].data["sends"]) == 1
    assert len(stores[second].data["sends"]) == 1


# Security review (2026-12-23): forged and malformed emails


@pytest.mark.parametrize(
    "value",
    [
        b"sam@example.org <eve@example.org>",
        b"<sam@example.org> <eve@example.org>",
        b"sam@example.org(<eve@example.org>)",
        b"sam@example.org, eve",
        b"eve, sam@example.org",
        b"eve\r\nFrom: sam@example.org",
        b"sam@example.org\r\nFrom: eve",
        b"friends: sam@example.org;",
        b'"sam@example.org <eve@example.org>',
        b"",
    ],
)
async def test_a_malformed_from_is_refused(
    hass: HomeAssistant, app: FakeApp, imap: FakeImap, value: bytes
) -> None:
    imap.add(email(raw_sender=value, sign=False))
    events = async_capture_events(hass, EVENT)
    await _setup(hass, app, imap)
    assert app.uploads == []
    assert events[0].data["refused"] == [{"filename": None, "reason": "bad_sender"}]


@pytest.mark.parametrize(
    "value",
    [
        b"sam@example.org",
        b"<sam@example.org>",
        b'"Smith, Sam <s@x>" <sam@example.org>',
        b"Sam J. Smith (home) <sam@example.org>",
        b"=?utf-8?q?S=C3=A4m?=\r\n <sam@example.org>",
        "Säm <sam@example.org>".encode(),
    ],
)
async def test_ordinary_from_forms_are_accepted(
    hass: HomeAssistant, app: FakeApp, imap: FakeImap, value: bytes
) -> None:
    imap.add(email(raw_sender=value))
    await _setup(hass, app, imap)
    assert len(app.uploads) == 1


async def test_pictures_in_an_attached_email_are_not_sent(
    hass: HomeAssistant, app: FakeApp, imap: FakeImap
) -> None:
    outer = message_from_bytes(
        email(pictures=[("mine.jpg", JPEG)], sign=False), policy=policy.SMTP
    )
    inner = message_from_bytes(
        email(sender="Eve <eve@evil.example>", pictures=[("eve.jpg", JPEG)]),
        policy=policy.SMTP,
    )
    outer.add_attachment(inner, filename="fwd.eml")
    imap.add(signed(outer.as_bytes()))
    events = async_capture_events(hass, EVENT)
    await _setup(hass, app, imap)
    assert [u.filename for u in app.uploads] == ["mine.jpg"]
    assert events[0].data["refused"] == [
        {"filename": "fwd.eml", "reason": "not_a_picture"}
    ]


async def test_a_line_break_in_from_does_not_block_later_emails(
    hass: HomeAssistant, app: FakeApp, imap: FakeImap
) -> None:
    imap.add(email(raw_sender=b"=?utf-8?q?x=0A?= <eve@evil.example>"))
    good = imap.add(email())
    events = async_capture_events(hass, EVENT)
    await _setup(hass, app, imap)
    assert len(app.uploads) == 1
    assert imap.seen(good)
    assert events[0].data["refused"] == [{"filename": None, "reason": "not_allowed"}]


async def test_an_email_that_cannot_be_handled_is_given_up_on(
    hass: HomeAssistant,
    app: FakeApp,
    imap: FakeImap,
    caplog: pytest.LogCaptureFixture,
) -> None:
    bad = imap.add(email(subject="broken"))
    imap.add(email(subject="fine"))
    events = async_capture_events(hass, EVENT)

    def caption(subject: str) -> str:
        if subject == "broken":
            raise ValueError("boom")
        return subject

    with patch("custom_components.unframeo.email_check.clean_caption", caption):
        entry = await _setup(hass, app, imap)
        assert _captions(app) == ["fine"]
        for _ in range(5):
            await _check(hass, entry)
    assert _captions(app) == ["fine"]
    assert not imap.seen(bad)
    assert hass.states.get(MAILBOX_REACHABLE).state == STATE_ON
    assert [e.data["refused"] for e in events if e.data["refused"]] == [
        [{"filename": None, "reason": "unreadable"}]
    ]
    assert len([r for r in caplog.records if "boom" in r.getMessage()]) == 4


def _mailbox_device(hass: HomeAssistant, entry: MockConfigEntry) -> dr.DeviceEntry:
    subentry_id = next(iter(entry.subentries))
    device = dr.async_get(hass).async_get_device_by_identifier(
        (DOMAIN, f"mailbox_{subentry_id}"), entry.entry_id
    )
    assert device
    return device


async def test_the_mailbox_device_link_is_not_deprecated(
    hass: HomeAssistant,
    app: FakeApp,
    imap: FakeImap,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """via_device stops working in Home Assistant 2027.8.0. On a first setup
    the frame's device does not exist yet when the mailbox links to it."""
    entry = await _setup(hass, app, imap)
    assert _mailbox_device(hass, entry).via_device_id == _device_id(hass, entry)
    assert "Detected that custom integration" not in caplog.text


async def test_a_mailbox_for_an_unpaired_frame_has_no_link(
    hass: HomeAssistant,
    app: FakeApp,
    imap: FakeImap,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Its frame's device is not brought back for the link."""
    entry = await _setup(hass, app, imap, frame="gone")
    assert _mailbox_device(hass, entry).via_device_id is None
    assert not dr.async_get(hass).async_get_device_by_identifier(
        (DOMAIN, "gone"), entry.entry_id
    )
    assert "Detected that custom integration" not in caplog.text


# Security review (2026-12-23, PLAN.md 22): who signed what, and for whom

EVIL = b"\xff\xd8\xff\xe0\x00\x10JFIF\x00EVIL" + bytes(300)
ELSEWHERE = "eve@evil.example"


def _part(data: bytes, boundary: bytes, nl: bytes = b"\r\n") -> bytes:
    """A MIME body with one picture. With a lone CR as `nl` the base64 is
    folded, so a mail server sees one long header."""
    text = base64.b64encode(data)
    lines = [text[i : i + 70] for i in range(0, len(text), 70)]
    return nl.join(
        [
            b"--" + boundary,
            b"Content-Type: image/jpeg",
            b"Content-Disposition: attachment; filename=evil.jpg",
            b"Content-Transfer-Encoding: base64",
            b"",
            (b"\r\n " if nl == b"\r" else nl).join(lines),
            b"--" + boundary + b"--",
            b"",
        ]
    )


def _hidden(*, to: str, sender: str = SENDER) -> bytes:
    """One header to a mail server, a whole email to Python."""
    return (
        b"X-Note: a\rFrom: "
        + sender.encode()
        + b"\rTo: "
        + to.encode()
        + b"\rContent-Type: multipart/mixed; boundary=zz\r\r"
        + _part(EVIL, b"zz", b"\r")
        + b"\r\n"
    )


def _attached() -> bytes:
    """Sam passes on Eve's email as an attachment."""
    inner = EmailMessage()
    inner["From"] = ELSEWHERE
    inner.set_content("look")
    inner.add_attachment(EVIL, maintype="image", subtype="jpeg", filename="evil.jpg")
    inner.set_boundary("INNER")
    outer = message_from_bytes(email(pictures=[], sign=False), policy=policy.SMTP)
    outer.add_attachment(inner)
    return outer.as_bytes()


NO_CONTENT_TYPE = [h for h in SIGNED if h != b"content-type"]
NO_TO = [h for h in SIGNED if h != b"to"]
NO_FROM_CC = [b"from", b"to", b"subject"]
FORGED = (
    b"Authentication-Results: mx.example.net; dkim=pass header.d=example.org; "
    b"dmarc=pass header.from=example.org\r\n"
)
SWAPPED = b"Content-Type: multipart/mixed; boundary=INNER\r\n"


def _flipped(raw: bytes) -> bytes:
    changed = raw.replace(b"Some photos", b"Same photos")
    assert changed != raw
    return changed


@pytest.mark.parametrize(
    ("raw", "reason"),
    [
        # Not allowed, no sender, not signed, signed by another, changed.
        (lambda: email(sender="Eve <eve@example.com>"), "not_allowed"),
        (lambda: email(sender=None, sign=False), "bad_sender"),
        (lambda: email(sign=False), "not_authenticated"),
        (lambda: FORGED + email(sign=False), "not_authenticated"),
        (
            lambda: signed(email(sign=False), domain="evil.example"),
            "not_authenticated",
        ),
        (lambda: signed(email(sign=False), domain="org"), "not_authenticated"),
        (lambda: FORGED + _flipped(email()), "not_authenticated"),
        (
            lambda: email().replace(b"s=s1;", b"s=s2;", 1),
            "not_authenticated",
        ),
        (
            lambda: signed(email(sign=False), signature_algorithm=b"rsa-sha1"),
            "not_authenticated",
        ),
        # 1. A signed email sent on, or altered.
        (lambda: email(to=ELSEWHERE), "not_addressed"),
        (lambda: email(to=None), "not_addressed"),
        (lambda: email(to=f'"{USERNAME}" <{ELSEWHERE}>'), "not_addressed"),
        (lambda: email(to=f'"a, {USERNAME}, b" <{ELSEWHERE}>'), "not_addressed"),
        (lambda: email(to=f"{ELSEWHERE} ({USERNAME})"), "not_addressed"),
        (
            lambda: (
                b"To: " + USERNAME.encode() + b"\r\n" + email(to=None, sign=False)
            ),
            "not_authenticated",
        ),
        (
            lambda: (
                f"To: {USERNAME}\r\n".encode()
                + signed(email(to=None, sign=False), NO_TO)
            ),
            "not_authenticated",
        ),
        (
            lambda: (
                f"Cc: {USERNAME}\r\n".encode()
                + signed(email(to=ELSEWHERE, sign=False), NO_FROM_CC)
            ),
            "not_authenticated",
        ),
        (
            lambda: (
                f"To: {USERNAME}\r\n".encode()
                + signed(email(to=ELSEWHERE, sign=False), SIGNED_ONCE)
            ),
            "malformed",
        ),
        (
            lambda: (b"Subject: mine\r\n" + signed(email(sign=False), SIGNED_ONCE)),
            "malformed",
        ),
        (
            lambda: (
                b"Message-ID: <n@evil.example>\r\n"
                + signed(email(sign=False), SIGNED_ONCE)
            ),
            "malformed",
        ),
        (lambda: SWAPPED + signed(_attached(), NO_CONTENT_TYPE), "malformed"),
        (
            lambda: (
                signed(email(pictures=[], sign=False), SIGNED_ONCE, length=True)
                + b"\r\n"
                + _part(EVIL, b"zz")
            ),
            "not_authenticated",
        ),
        # 6. Read one way by a mail server and another by Python.
        (lambda: _hidden(to=USERNAME) + email(to=ELSEWHERE), "malformed"),
        (
            lambda: (
                _hidden(to=USERNAME) + email(sender="eve@example.org", to=ELSEWHERE)
            ),
            "malformed",
        ),
        (lambda: b"X-Note: a\nX-Other: b\r\n" + email(), "malformed"),
        (lambda: b"X-Note: a\0b\r\n" + email(), "malformed"),
        (lambda: b"X Note: a\r\n" + email(), "malformed"),
        (lambda: b"From : eve@example.org\r\n" + email(), "malformed"),
        (lambda: b" X-Note: a\r\n" + email(), "malformed"),
        (lambda: b"From sam Mon Jan 1\r\n" + email(), "malformed"),
    ],
)
async def test_refused_emails(
    hass: HomeAssistant,
    app: FakeApp,
    imap: FakeImap,
    caplog: pytest.LogCaptureFixture,
    raw: Any,
    reason: str,
) -> None:
    uid = imap.add(raw())
    events = async_capture_events(hass, EVENT)
    with caplog.at_level(logging.WARNING):
        entry = await _setup(hass, app, imap)
        await _check(hass, entry)
    assert app.uploads == []
    assert not imap.seen(uid)
    assert [e.data["refused"] for e in events] == [
        [{"filename": None, "reason": reason}]
    ]
    logged = [r for r in caplog.records if r.levelno >= logging.WARNING]
    assert len([r for r in logged if reason in r.getMessage()]) == 1
    assert not [r for r in logged if "dkim" in r.name]


@pytest.mark.parametrize(
    "raw",
    [
        lambda: signed(email(sign=False), SIGNED_ONCE),
        lambda: signed(email(sign=False), domain="EXAMPLE.org"),
        # Another domain's signature, or a broken one, does not undo Sam's.
        lambda: signed(email(), domain="list.example"),
        lambda: email().replace(b"s=s1;", b"s=s2;", 1) + b"",
        lambda: b"DKIM-Signature: nonsense\r\n" + email(),
        lambda: b"Authentication-Results: x; dmarc=fail\r\n" + email(),
        lambda: email(sender=f"Sam <{SENDER.upper()}>"),
        lambda: email(subject="A subject that goes on " * 10),
        lambda: email(to=f"{ELSEWHERE}, Frame <{USERNAME.upper()}>"),
        lambda: email(to=ELSEWHERE, cc=USERNAME),
    ],
)
async def test_signed_emails_to_the_frame_are_accepted(
    hass: HomeAssistant,
    app: FakeApp,
    imap: FakeImap,
    raw: Any,
    request: pytest.FixtureRequest,
) -> None:
    data = raw()
    if b"s=s2;" in data:  # its own signature broken: add a good one below
        head, _, rest = data.partition(b"From:")
        data = head + signed(b"From:" + rest)
    imap.add(data)
    await _setup(hass, app, imap)
    assert len(app.uploads) == 1


@pytest.mark.parametrize(
    ("mine", "to", "sent"),
    [
        (["sam.smith@gmail.com"], "samsmith@gmail.com", 1),
        (["samsmith@gmail.com"], "S.a.m.Smith@googlemail.com", 1),
        (["samsmith+k7q2@gmail.com"], "sam.smith+k7q2@gmail.com", 1),
        (["samsmith+k7q2@gmail.com"], "samsmith@gmail.com", 0),
        (["samsmith+k7q2@gmail.com"], "samsmith+other@gmail.com", 0),
        (["samsmith@gmail.com"], "samsmith+k7q2@gmail.com", 0),
        (["samsmith+k.7@gmail.com"], "samsmith+k7@gmail.com", 0),
        (["sam.smith@example.com"], "samsmith@example.com", 0),
        (["one@example.com", "two@example.com"], "two@example.com", 1),
    ],
)
async def test_the_frames_address(
    hass: HomeAssistant,
    app: FakeApp,
    imap: FakeImap,
    mine: list[str],
    to: str,
    sent: int,
) -> None:
    imap.add(email(to=to))
    await _setup(hass, app, imap, frame_addresses=mine)
    assert len(app.uploads) == sent


async def test_an_unsigned_email_to_another_address_is_not_downloaded(
    hass: HomeAssistant, app: FakeApp, imap: FakeImap
) -> None:
    imap.add(email(to=ELSEWHERE))
    await _setup(hass, app, imap)
    assert imap.body_fetches == []


async def test_a_dns_failure_leaves_the_email_for_later(
    hass: HomeAssistant, app: FakeApp, imap: FakeImap
) -> None:
    slow = imap.add(email(subject="slow"))
    events = async_capture_events(hass, EVENT)
    with patch(
        "custom_components.unframeo.dkim_check.lookup", side_effect=DnsUnavailable
    ):
        entry = await _setup(hass, app, imap)
    assert app.uploads == []
    assert events == []
    await _check(hass, entry)
    assert _captions(app) == ["slow"]
    assert imap.seen(slow)


async def test_a_dns_failure_does_not_hold_up_other_emails(
    hass: HomeAssistant, app: FakeApp, imap: FakeImap
) -> None:
    imap.add(signed(email(sign=False, subject="slow")).replace(b"s=s1;", b"s=bad;", 1))
    imap.add(email(subject="fine"))

    def flaky(name: bytes, timeout: float = 5) -> bytes | None:
        if name.startswith(b"bad."):
            raise DnsUnavailable
        return lookup(name)

    with patch("custom_components.unframeo.dkim_check.lookup", flaky):
        await _setup(hass, app, imap)
    assert _captions(app) == ["fine"]


async def test_a_dns_failure_for_a_day_gives_up(
    hass: HomeAssistant, app: FakeApp, imap: FakeImap, freezer: FrozenDateTimeFactory
) -> None:
    uid = imap.add(email())
    events = async_capture_events(hass, EVENT)
    with patch(
        "custom_components.unframeo.dkim_check.lookup", side_effect=DnsUnavailable
    ):
        entry = await _setup(hass, app, imap)
        freezer.tick(timedelta(hours=23))
        await _check(hass, entry)
        assert events == []
        freezer.tick(timedelta(hours=1, minutes=1))
        await _check(hass, entry)
    assert app.uploads == []
    assert not imap.seen(uid)
    assert [e.data["refused"] for e in events] == [
        [{"filename": None, "reason": "key_unavailable"}]
    ]


@pytest.mark.parametrize(
    ("answer", "expected"),
    [
        (dns.resolver.NXDOMAIN(), None),
        (dns.resolver.NoAnswer(), None),
        (dns.resolver.LifetimeTimeout(timeout=5, errors=[]), DnsUnavailable),
        (dns.resolver.NoNameservers(), DnsUnavailable),
        (dns.resolver.NoResolverConfiguration(), DnsUnavailable),
        (OSError(), DnsUnavailable),
    ],
)
def test_lookup_tells_no_key_from_no_answer(answer: Exception, expected: Any) -> None:
    with patch("dns.resolver.resolve", side_effect=answer):
        if expected is None:
            assert real_lookup(b"s1._domainkey.example.org.") is None
        else:
            with pytest.raises(expected):
                real_lookup(b"s1._domainkey.example.org.")


async def _submit_new(
    hass: HomeAssistant, app: FakeApp, imap: FakeImap, **overrides: Any
) -> tuple[MockConfigEntry, dict[str, Any]]:
    entry = make_entry(app)
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    result = await _add_flow(hass, entry)
    assert result["step_id"] == "user"
    result = await hass.config_entries.subentries.async_configure(
        result["flow_id"], _connection(imap, **overrides)
    )
    return entry, result


@pytest.mark.parametrize(
    ("overrides", "addresses"),
    [
        ({}, [USERNAME]),
        ({"frame_addresses": []}, [USERNAME]),
        ({"frame_addresses": ["Frames+K7@example.com"]}, ["frames+k7@example.com"]),
    ],
)
async def test_adding_a_mailbox(
    hass: HomeAssistant,
    app: FakeApp,
    imap: FakeImap,
    overrides: dict[str, Any],
    addresses: list[str],
) -> None:
    entry, result = await _submit_new(hass, app, imap, **overrides)
    assert result["type"] is FlowResultType.CREATE_ENTRY
    (added,) = entry.subentries.values()
    assert added.data["frame_addresses"] == addresses
    assert added.data["password"] == PASSWORD
    assert added.title == USERNAME


def _old_data(imap: FakeImap, **overrides: Any) -> dict[str, Any]:
    """A mailbox as 0.4.0b0 and 0.4.0b1 stored it."""
    data = mailbox_data(
        imap, trusted_server="mx.example.net", trust_mailbox=True, **overrides
    )
    del data["frame_addresses"]
    return data


async def test_an_older_mailbox_uses_its_username_as_address(
    hass: HomeAssistant, app: FakeApp, imap: FakeImap
) -> None:
    imap.add(email())
    imap.add(email(sign=False))
    entry = make_entry(app, subentry(_old_data(imap)))
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    data = entry.subentries[SUBENTRY_ID].data
    assert data["frame_addresses"] == [USERNAME]
    assert "trusted_server" not in data
    assert "trust_mailbox" not in data
    assert len(app.uploads) == 1


async def test_an_older_mailbox_without_an_address_asks_for_one(
    hass: HomeAssistant, app: FakeApp, imap: FakeImap
) -> None:
    imap.add(email())
    entry = make_entry(app, subentry(_old_data(imap, username="sam")))
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    issues = ir.async_get(hass)
    issue = f"mailbox_address_{SUBENTRY_ID}"
    assert imap.logins == 0
    assert app.uploads == []
    assert issues.async_get_issue(DOMAIN, issue) is not None
    result = await hass.config_entries.subentries.async_init(
        (entry.entry_id, "mailbox"),
        context={"source": "reconfigure", "subentry_id": SUBENTRY_ID},
    )
    result = await hass.config_entries.subentries.async_configure(
        result["flow_id"], mailbox_data(imap)
    )
    assert result["reason"] == "reconfigure_successful"
    await hass.async_block_till_done(wait_background_tasks=True)
    assert issues.async_get_issue(DOMAIN, issue) is None
    assert len(app.uploads) == 1


async def test_the_downloaded_email_is_checked_not_only_its_headers(
    hass: HomeAssistant, app: FakeApp, imap: FakeImap
) -> None:
    """The headers and the whole email are fetched separately."""
    imap.add(email(to=ELSEWHERE))
    shown = email().partition(b"\r\n\r\n")[0] + b"\r\n\r\n"
    events = async_capture_events(hass, EVENT)
    with patch(
        "custom_components.unframeo.mailbox.Mailbox.header",
        lambda self, uid: Header(uid, 1000, shown),
    ):
        await _setup(hass, app, imap)
    assert app.uploads == []
    assert events[0].data["refused"] == [{"filename": None, "reason": "not_addressed"}]


@pytest.mark.parametrize(
    ("covered", "expected"), [(b"h=from : to;", True), (b"h=to;", False)]
)
def test_a_signature_must_cover_from(covered: bytes, expected: bool) -> None:
    raw = re.sub(rb"h=[^;]*;", covered, email(), count=1)
    with patch("dkim.DKIM.verify", return_value=True):
        assert signed_by(raw, "example.org", ["to"]) is expected
