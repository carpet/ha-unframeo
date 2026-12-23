"""Tests for sending pictures by email (PLAN.md 20). Written before the code.

A fake IMAP server (fake_imap.py) stands in for the mailbox; the fake app
records each send.
"""

from __future__ import annotations

from collections.abc import AsyncGenerator
from datetime import timedelta
from email import message_from_bytes, policy
from email.message import EmailMessage
from email.utils import format_datetime, make_msgid
import json
import logging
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
from custom_components.unframeo.email_check import clean_caption

SUBENTRY_ID = "01JMAILBOX0000000000000001"
SENDER = "sam@example.org"
TRUSTED = "mx.example.net"
LAST_EMAIL = "sensor.frame_example_com_last_email"
MAILBOX_REACHABLE = "binary_sensor.frame_example_com_mailbox_reachable"
EVENT = "unframeo_email"
JPEG = b"\xff\xd8\xff\xe0\x00\x10JFIF\x00" + bytes(2000)
PNG = b"\x89PNG\r\n\x1a\n" + bytes(2000)
PASS = (
    f"{TRUSTED}; dkim=pass header.i=@example.org header.s=s1; "
    "spf=pass smtp.mailfrom=example.org; dmarc=pass (p=NONE) header.from=example.org"
)


def email(
    *,
    sender: str | list[str] | None = f"Sam <{SENDER}>",
    subject: str = "Christmas",
    pictures: list[tuple[str, bytes]] | None = None,
    auth: list[str] | None = None,
    inline: list[tuple[str, bytes]] | None = None,
    others: list[tuple[str, str, str, bytes]] | None = None,
) -> bytes:
    """An email as a provider would store it. `auth` holds the
    Authentication-Results values, topmost first (default: one passing
    header from the trusted server)."""
    msg = EmailMessage()
    for value in [PASS] if auth is None else auth:
        msg["Authentication-Results"] = value
    if isinstance(sender, list):
        msg["From"] = ", ".join(sender)
    elif sender is not None:
        msg["From"] = sender
    msg["To"] = USERNAME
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
    return msg.as_bytes(policy=policy.SMTP)


def mailbox_data(imap: FakeImap, **overrides: Any) -> dict[str, Any]:
    return {
        "server": imap.host,
        "port": imap.port,
        "username": USERNAME,
        "password": PASSWORD,
        "folder": "INBOX",
        "allowed_senders": [SENDER],
        "trusted_server": TRUSTED,
        "trust_mailbox": False,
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
    with patch(
        "custom_components.unframeo.mailbox.ssl_context",
        return_value=fake.client_context,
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


@pytest.mark.parametrize(
    ("kwargs", "reason"),
    [
        ({"sender": "Eve <eve@example.com>"}, "not_allowed"),
        (
            {"auth": [f"{TRUSTED}; dkim=fail header.i=@example.org; dmarc=fail"]},
            "not_authenticated",
        ),
        ({"auth": []}, "not_authenticated"),
        # A pass written by someone else, on top or below, does not count.
        (
            {"auth": [PASS.replace(TRUSTED, "evil.example"), f"{TRUSTED}; dmarc=fail"]},
            "not_authenticated",
        ),
        (
            {"auth": [f"{TRUSTED}; dmarc=fail", PASS.replace(TRUSTED, "evil.example")]},
            "not_authenticated",
        ),
        ({"auth": [PASS.replace(TRUSTED, "evil.example")]}, "not_authenticated"),
        (
            {"auth": [f"{TRUSTED}; spf=pass smtp.mailfrom=example.org"]},
            "not_authenticated",
        ),
        # DKIM for another domain is not DKIM for the sender.
        (
            {"auth": [f"{TRUSTED}; dkim=pass header.d=other.example; dmarc=none"]},
            "not_authenticated",
        ),
        ({"sender": [f"<{SENDER}>", "<eve@example.com>"]}, "bad_sender"),
        ({"sender": None}, "bad_sender"),
    ],
)
async def test_refused_senders(
    hass: HomeAssistant,
    app: FakeApp,
    imap: FakeImap,
    caplog: pytest.LogCaptureFixture,
    kwargs: dict[str, Any],
    reason: str,
) -> None:
    uid = imap.add(email(**kwargs))
    events = async_capture_events(hass, EVENT)
    with caplog.at_level(logging.WARNING):
        entry = await _setup(hass, app, imap)
        await _check(hass, entry)
    assert app.uploads == []
    assert not imap.seen(uid)
    assert len(events) == 1
    assert events[0].data["sent"] == []
    assert events[0].data["refused"] == [{"filename": None, "reason": reason}]
    logged = [r for r in caplog.records if r.name.startswith("custom_components")]
    assert len([r for r in logged if reason in r.getMessage()]) == 1


@pytest.mark.parametrize(
    "auth",
    [
        [f"{TRUSTED}; dkim=pass header.d=example.org; dmarc=none"],
        [f"{TRUSTED}; dkim=pass header.i=@example.org"],
        [f"{TRUSTED.upper()}; dmarc=pass header.from=EXAMPLE.ORG"],
    ],
)
async def test_accepted_authentication(
    hass: HomeAssistant, app: FakeApp, imap: FakeImap, auth: list[str]
) -> None:
    imap.add(email(sender=f"Sam <{SENDER.upper()}>", auth=auth))
    await _setup(hass, app, imap)
    assert len(app.uploads) == 1


# 3. The mailbox's own filtering


async def test_trusting_the_mailbox_needs_no_header(
    hass: HomeAssistant, app: FakeApp, imap: FakeImap
) -> None:
    imap.add(email(auth=[]))
    await _setup(hass, app, imap, trust_mailbox=True, trusted_server="")
    assert len(app.uploads) == 1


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
            "trusted_server": TRUSTED,
            "trust_mailbox": False,
            "allowed_senders": 1,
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


async def test_adding_a_mailbox_fills_in_the_trusted_server(
    hass: HomeAssistant, app: FakeApp, imap: FakeImap
) -> None:
    imap.add(email(auth=["mx.provider.example; dmarc=pass header.from=example.org"]))
    entry = make_entry(app)
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    result = await _add_flow(hass, entry)
    assert result["step_id"] == "user"
    result = await hass.config_entries.subentries.async_configure(
        result["flow_id"], _connection(imap)
    )
    assert result["step_id"] == "senders"
    schema = result["data_schema"].schema
    default = next(k for k in schema if k == "trusted_server").default()
    assert default == "mx.provider.example"
    result = await hass.config_entries.subentries.async_configure(
        result["flow_id"],
        {"trusted_server": "mx.provider.example", "trust_mailbox": False},
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    (added,) = entry.subentries.values()
    assert added.data["trusted_server"] == "mx.provider.example"
    assert added.data["password"] == PASSWORD
    assert added.title == USERNAME


async def test_adding_a_mailbox_to_an_empty_folder(
    hass: HomeAssistant, app: FakeApp, imap: FakeImap
) -> None:
    entry = make_entry(app)
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    result = await _add_flow(hass, entry)
    result = await hass.config_entries.subentries.async_configure(
        result["flow_id"], _connection(imap)
    )
    schema = result["data_schema"].schema
    assert next(k for k in schema if k == "trusted_server").default() == ""


@pytest.mark.parametrize(
    ("overrides", "error_key"),
    [
        ({"password": "wrong"}, "invalid_auth"),
        ({"folder": "Nope"}, "bad_folder"),
        ({"port": 1}, "cannot_connect"),
        ({"allowed_senders": ["not an address"]}, "bad_senders"),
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


def _from(value: bytes, **kwargs: Any) -> bytes:
    """An email whose From header is exactly `value`."""
    old = f"From: Sam <{SENDER}>".encode()
    raw = email(**kwargs)
    assert old in raw
    return raw.replace(old, b"From: " + value)


@pytest.mark.parametrize(
    "auth",
    [
        # Text the sender chose (the envelope sender, a DKIM identity), copied
        # by the provider into a quoted string, a comment or an encoded word.
        'spf=pass smtp.mailfrom="x; dmarc=pass header.from=example.org "@evil.example',
        'spf=pass smtp.mailfrom="x\\"; dkim=pass header.d=example.org "@evil.example',
        'spf=pass (of "x);dkim=pass header.d=example.org;("@evil.example is ok)',
        "spf=pass (a (b); dkim=pass header.d=example.org )",
        "spf=pass (a \\); dkim=pass header.d=example.org )",
        'dkim=pass header.d=evil.example header.i="a@example.org b"@evil.example',
        "spf=pass smtp.mailfrom==?utf-8?q?x=3B_dkim=3Dpass_header.d=3Dexample.org_?="
        "@evil.example",
        # Unfinished quotes and comments.
        'dkim=pass header.d=example.org; spf=pass smtp.mailfrom="x',
        "dkim=pass header.d=example.org; spf=pass (x",
        # A pass that names no domain, and passes contradicted by a fail.
        "dmarc=pass",
        "dkim=pass header.d=evil.example; dmarc=pass",
        "dkim=pass header.d=example.org; dmarc=fail header.from=example.org",
    ],
)
async def test_a_forged_pass_is_not_believed(
    hass: HomeAssistant, app: FakeApp, imap: FakeImap, auth: str
) -> None:
    # dmarc=none, not fail: the parsing alone must hold.
    # Raw bytes: EmailMessage would decode an encoded word when writing it.
    value = f"{TRUSTED}; {auth}; dmarc=none"
    imap.add(f"Authentication-Results: {value}\r\n".encode() + email(auth=[]))
    events = async_capture_events(hass, EVENT)
    await _setup(hass, app, imap)
    assert app.uploads == []
    assert events[0].data["refused"] == [
        {"filename": None, "reason": "not_authenticated"}
    ]


@pytest.mark.parametrize(
    "auth",
    [
        'dkim=pass (2048-bit key; "sam" key) header.i="sam x"@example.org',
        "spf=pass (a (nested; one) b) smtp.mailfrom=example.org;\r\n"
        " dmarc=pass (p=NONE) header.from=example.org",
        "dkim/1=pass header.d=example.org",
        # Another signature failing does not undo the sender's own.
        "dkim=fail header.d=list.example; dkim=pass header.d=example.org",
    ],
)
async def test_valid_verdicts_with_quotes_and_comments_are_accepted(
    hass: HomeAssistant, app: FakeApp, imap: FakeImap, auth: str
) -> None:
    imap.add(
        b"Authentication-Results: " + f"{TRUSTED}; {auth}\r\n".encode() + email(auth=[])
    )
    await _setup(hass, app, imap)
    assert len(app.uploads) == 1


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
        b"sam@example.org\r\nFrom : eve@example.org",
        b"friends: sam@example.org;",
        b'"sam@example.org <eve@example.org>',
        b"",
    ],
)
async def test_a_malformed_from_is_refused(
    hass: HomeAssistant, app: FakeApp, imap: FakeImap, value: bytes
) -> None:
    imap.add(_from(value))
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
    imap.add(_from(value))
    await _setup(hass, app, imap)
    assert len(app.uploads) == 1


@pytest.mark.parametrize(
    ("trusted", "auth", "sent"),
    [
        # The named server's verdict is used when it wrote one.
        (TRUSTED, [f"{TRUSTED}; dmarc=fail header.from=example.org"], 0),
        (TRUSTED, [f"{TRUSTED}; spf=pass smtp.mailfrom=example.org"], 0),
        (TRUSTED, [PASS], 1),
        (TRUSTED, [], 1),
        (TRUSTED, ["other.example; dmarc=none"], 1),
        # A DMARC fail counts whoever wrote it.
        ("", ["other.example; dmarc=fail header.from=example.org"], 0),
        ("", ["spf=fail smtp.mailfrom=evil.example; dmarc=fail"], 0),
        ("", ["dmarc=fail header.from=example.org"], 0),
        ("", ["other.example; dmarc=none"], 1),
    ],
)
async def test_trusting_the_mailbox_still_heeds_a_verdict(
    hass: HomeAssistant,
    app: FakeApp,
    imap: FakeImap,
    trusted: str,
    auth: list[str],
    sent: int,
) -> None:
    imap.add(email(auth=auth))
    await _setup(hass, app, imap, trust_mailbox=True, trusted_server=trusted)
    assert len(app.uploads) == sent


async def test_pictures_in_an_attached_email_are_not_sent(
    hass: HomeAssistant, app: FakeApp, imap: FakeImap
) -> None:
    outer = message_from_bytes(email(pictures=[("mine.jpg", JPEG)]), policy=policy.SMTP)
    inner = message_from_bytes(
        email(sender="Eve <eve@evil.example>", pictures=[("eve.jpg", JPEG)]),
        policy=policy.SMTP,
    )
    outer.add_attachment(inner, filename="fwd.eml")
    imap.add(outer.as_bytes())
    events = async_capture_events(hass, EVENT)
    await _setup(hass, app, imap)
    assert [u.filename for u in app.uploads] == ["mine.jpg"]
    assert events[0].data["refused"] == [
        {"filename": "fwd.eml", "reason": "not_a_picture"}
    ]


async def test_a_line_break_in_from_does_not_block_later_emails(
    hass: HomeAssistant, app: FakeApp, imap: FakeImap
) -> None:
    imap.add(_from(b"=?utf-8?q?x=0A?= <eve@evil.example>"))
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


async def _senders_step(
    hass: HomeAssistant, app: FakeApp, imap: FakeImap
) -> dict[str, Any]:
    entry = make_entry(app)
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    result = await hass.config_entries.subentries.async_init(
        (entry.entry_id, "mailbox"), context={"source": "user"}
    )
    data = mailbox_data(imap)
    del data["trusted_server"], data["trust_mailbox"]
    return await hass.config_entries.subentries.async_configure(result["flow_id"], data)


async def test_adding_a_mailbox_shows_where_the_name_came_from(
    hass: HomeAssistant, app: FakeApp, imap: FakeImap
) -> None:
    imap.add(email(subject="[win](https://evil.example) <b>"))
    result = await _senders_step(hass, app, imap)
    shown = result["description_placeholders"]
    assert shown["detected"].replace("\\", "") == TRUSTED
    assert shown["email_from"].replace("\\", "") == SENDER
    # The sender chose the subject, and the form renders Markdown.
    assert shown["email_subject"].startswith("\\[win\\]\\(https\\:")
    assert shown["email_date"] != "-"


async def test_adding_a_mailbox_with_an_unreadable_newest_email(
    hass: HomeAssistant, app: FakeApp, imap: FakeImap
) -> None:
    imap.add(_from(b"=?utf-8?q?x=0A?= <eve@evil.example>, sam@example.org"))
    result = await _senders_step(hass, app, imap)
    assert result["step_id"] == "senders"
    assert result["description_placeholders"]["email_from"] == "-"


async def test_a_result_is_not_taken_for_a_server_name(
    hass: HomeAssistant, app: FakeApp, imap: FakeImap
) -> None:
    imap.add(email(auth=["spf=pass smtp.mailfrom=example.org; dmarc=pass"]))
    result = await _senders_step(hass, app, imap)
    assert result["description_placeholders"]["detected"] == "-"
    for trust in (False, True):
        result = await hass.config_entries.subentries.async_configure(
            result["flow_id"], {"trusted_server": "spf=pass", "trust_mailbox": trust}
        )
        assert result["type"] is FlowResultType.FORM
        assert result["errors"] == {"base": "bad_trusted_server"}


async def test_reconfigure_refuses_a_result_as_server_name(
    hass: HomeAssistant, app: FakeApp, imap: FakeImap
) -> None:
    entry = await _setup(hass, app, imap)
    result = await hass.config_entries.subentries.async_init(
        (entry.entry_id, "mailbox"),
        context={"source": "reconfigure", "subentry_id": SUBENTRY_ID},
    )
    result = await hass.config_entries.subentries.async_configure(
        result["flow_id"],
        {**mailbox_data(imap), "password": "", "trusted_server": "spf=pass"},
    )
    assert result["errors"] == {"base": "bad_trusted_server"}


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
