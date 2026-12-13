"""Tests for deleting photos and asking for permission (PLAN.md 15.4, 15.6).

Written before the code: they describe what cli.py should do.
"""

from __future__ import annotations

import asyncio
import dataclasses
import os
import time

from conftest import FAST, Fake, response
import pytest

from unframeo_app.cli import Timeouts, UnframeoError, classify_error


def fast(**extra: float) -> Timeouts:
    """FAST plus the new delete and permission limits."""
    return dataclasses.replace(FAST, **{"delete": 2, "permission": 2, **extra})


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


def test_default_timeouts() -> None:
    t = Timeouts()
    # 120 s acknowledgement wait plus the connection (15.4).
    assert t.delete == 180
    assert t.permission == 120


# Delete


async def test_delete_argv_and_result(fake: Fake) -> None:
    fake.write_config()
    fake.script(delete=response("delete_ok"))
    unframeo = fake.unframeo(timeouts=fast())
    n = await unframeo.delete([1765190400123, 1765190400456], frame="frame1")
    assert n == 2
    (call,) = fake.calls()
    assert call["command"] == "delete"
    assert call["args"] == ["1765190400123", "1765190400456"]
    assert call["flags"]["-timeout"] == "2s"
    assert call["flags"]["-frame"] == "frame1"


async def test_delete_success_without_removed_line_fails(fake: Fake) -> None:
    fake.write_config()
    fake.script(delete={"exit": 0, "stdout": "", "stderr": ""})
    unframeo = fake.unframeo(timeouts=fast())
    with pytest.raises(UnframeoError) as err:
        await unframeo.delete([1])
    assert err.value.code == "failed"


async def test_delete_not_paired(fake: Fake) -> None:
    unframeo = fake.unframeo(timeouts=fast())
    with pytest.raises(UnframeoError) as err:
        await unframeo.delete([1])
    assert err.value.code == "not_paired"
    assert fake.calls() == []


@pytest.mark.parametrize(
    ("fixture", "code"),
    [
        ("delete_missing_permission", "missing_permission"),
        ("delete_missing_photo", "missing_photo"),
        ("delete_declined", "declined"),
        ("delete_ack_timeout", "timeout"),
    ],
)
async def test_delete_errors(fake: Fake, fixture: str, code: str) -> None:
    fake.write_config()
    fake.script(delete=response(fixture))
    unframeo = fake.unframeo(timeouts=fast())
    with pytest.raises(UnframeoError) as err:
        await unframeo.delete([1])
    assert err.value.code == code


async def test_missing_permission_message_drops_the_shell_hint(fake: Fake) -> None:
    fake.write_config()
    fake.script(delete=response("delete_missing_permission"))
    unframeo = fake.unframeo(timeouts=fast())
    with pytest.raises(UnframeoError) as err:
        await unframeo.delete([1])
    message = str(err.value)
    assert "this pairing may not do that" in message
    assert "unframeo permission" not in message


# Error classification


@pytest.mark.parametrize(
    ("fixture", "code"),
    [
        ("delete_missing_permission", "missing_permission"),
        ("delete_missing_photo", "missing_photo"),
        ("delete_declined", "declined"),
        ("permission_not_approved", "not_approved"),
        # A Deny's real error code is unknown, so any refusal of the
        # permission request is a decline, whatever reason follows.
        ("permission_denied_declined", "declined"),
        ("permission_denied_missing_permission", "declined"),
        ("permission_denied_unauthorized", "declined"),
        # Existing codes keep working.
        ("not_authorised", "not_authorised"),
        ("deadline", "timeout"),
    ],
)
def test_classify(fixture: str, code: str) -> None:
    assert classify_error(response(fixture)["stderr"]) == code


# Permission


async def test_permission_already(fake: Fake) -> None:
    fake.write_config()
    fake.script(permission=response("permission_already"))
    unframeo = fake.unframeo(timeouts=fast())
    asked: list[bool] = []
    result = await unframeo.permission_manage(on_asked=lambda: asked.append(True))
    assert result == "already"
    assert asked == []
    (call,) = fake.calls()
    assert call["command"] == "permission"
    assert call["args"] == ["manage"]
    assert call["flags"]["-timeout"] == "2s"


async def test_permission_granted_reports_asked_while_waiting(fake: Fake) -> None:
    fake.write_config()
    fake.script(permission=response("permission_granted", sleep=0.6))
    unframeo = fake.unframeo(timeouts=fast())
    asked_at: list[float] = []
    busy_when_asked: list[bool] = []

    def on_asked() -> None:
        asked_at.append(time.monotonic())
        busy_when_asked.append(unframeo.busy)

    result = await unframeo.permission_manage(frame="frame1", on_asked=on_asked)
    done = time.monotonic()
    assert result == "granted"
    assert len(asked_at) == 1
    # The page hears about the prompt while the command is still waiting.
    assert done - asked_at[0] >= 0.4
    assert busy_when_asked == [True]
    assert fake.calls()[0]["flags"]["-frame"] == "frame1"


async def test_permission_wait_sets_timeout(fake: Fake) -> None:
    fake.write_config()
    fake.script(permission=response("permission_already"))
    unframeo = fake.unframeo(timeouts=fast())
    await unframeo.permission_manage(wait=1.5)
    assert fake.calls()[0]["flags"]["-timeout"] == "1.5s"


@pytest.mark.parametrize(
    ("fixture", "code"),
    [
        ("permission_not_approved", "not_approved"),
        ("permission_denied_declined", "declined"),
        ("permission_denied_missing_permission", "declined"),
        ("permission_denied_unauthorized", "declined"),
    ],
)
async def test_permission_refused(fake: Fake, fixture: str, code: str) -> None:
    fake.write_config()
    fake.script(permission=response(fixture))
    unframeo = fake.unframeo(timeouts=fast())
    with pytest.raises(UnframeoError) as err:
        await unframeo.permission_manage()
    assert err.value.code == code


async def test_permission_cancel_kills_the_child_and_frees_the_lock(
    fake: Fake,
) -> None:
    fake.write_config()
    fake.script(permission=response("permission_granted", sleep=30))
    unframeo = fake.unframeo(timeouts=fast(permission=60))
    asked = asyncio.Event()
    task = asyncio.create_task(unframeo.permission_manage(on_asked=asked.set))
    await asyncio.wait_for(asked.wait(), 5)
    pid = fake.calls()[0]["pid"]
    assert _alive(pid)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert not _alive(pid)
    assert not unframeo.busy
