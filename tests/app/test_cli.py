"""Tests for the unframeo CLI wrapper."""

from __future__ import annotations

import asyncio
from dataclasses import replace
import logging
import os
from pathlib import Path

from conftest import CONFIG_ONE_FRAME, FAST, FIXTURES, Fake, response
import pytest

from unframeo_app.cli import (
    FrameInfo,
    SendResult,
    UnframeoError,
    classify_error,
    parse_info,
    parse_sent,
)


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    # A zombie still answers kill(0); it is dead for our purposes.
    try:
        with open(f"/proc/{pid}/stat") as f:
            return f.read().split()[2] != "Z"
    except FileNotFoundError:
        return False


# Parsers


def test_parse_info_local() -> None:
    info = parse_info(FIXTURES["info_local"]["stdout"])
    assert info == FrameInfo(
        frame="frame1",
        reached_over="local",
        address="192.168.1.50:41234",
        name="Kitchen",
        placement="Kitchen shelf",
        screen=(1280, 800),
        may_view=False,
        may_manage=False,
        max_video=(1280, 720),
    )


def test_parse_info_relay_without_optional_lines() -> None:
    info = parse_info(FIXTURES["info_relay_minimal"]["stdout"])
    assert info.reached_over == "relay"
    assert info.address is None
    assert info.placement is None
    assert info.max_video is None
    assert info.may_view is True


@pytest.mark.parametrize("key", ["max_video_width", "max_video_height"])
def test_parse_info_with_one_video_limit_has_none(key: str) -> None:
    """Each is left out when zero (omitempty), so one can come alone."""
    info = parse_info(
        '{"frame": "frame1", "via": "the relay", "name": "K", "screen_width": 1,'
        f' "screen_height": 1, "may_view": true, "may_manage": true, "{key}": 720}}\n'
    )
    assert info.max_video is None


@pytest.mark.parametrize(
    "text",
    [
        "",
        "frame1\n",
        "[]\n",
        '{"frame": "frame1"}\n',
        '{"frame": "frame1", "via": "a pigeon", "name": "K", "screen_width": 1,'
        ' "screen_height": 1, "may_view": true, "may_manage": true}\n',
        '{"frame": "frame1", "via": "the relay", "name": "K", "screen_width": "1",'
        ' "screen_height": 1, "may_view": true, "may_manage": true}\n',
        '{"frame": "frame1", "via": "the relay", "name": "K", "screen_width": 1,'
        ' "screen_height": 1, "may_view": "yes", "may_manage": true}\n',
    ],
    ids=["empty", "text", "array", "missing-keys", "bad-via", "bad-size", "bad-bool"],
)
def test_parse_info_rejects_unexpected_output(text: str) -> None:
    with pytest.raises(UnframeoError) as err:
        parse_info(text)
    assert err.value.code == "failed"


def test_parse_sent() -> None:
    assert parse_sent(FIXTURES["send_ok"]["stdout"]) == SendResult(
        id=1765190400123, frame="frame1"
    )


def test_parse_sent_negative_and_large_ids() -> None:
    text = '{"frame":"Hall to landing","path":"/x/photo.jpg","id":"-9223372036854775808"}\n'
    assert parse_sent(text) == SendResult(id=-(2**63), frame="Hall to landing")


@pytest.mark.parametrize(
    "text",
    [
        "",
        "Sent something odd\n",
        '{"frame":"frame1","path":"/x"}\n',
        '{"frame":"frame1","path":"/x","id":"abc"}\n',
        '{"frame":"frame1","path":"/x","id":12}\n',
    ],
    ids=["empty", "text", "no-id", "not-digits", "number-not-string"],
)
def test_parse_sent_without_result(text: str) -> None:
    assert parse_sent(text) is None


@pytest.mark.parametrize(
    ("fixture", "code"),
    [
        ("pair_bad_grid_code", "bad_code"),
        ("pair_code_not_accepted", "bad_code"),
        ("not_authorised", "not_authorised"),
        ("no_config", "not_paired"),
        ("no_frame_paired", "not_paired"),
        ("no_default_frame", "not_paired"),
        ("did_not_answer", "unreachable"),
        ("not_reached_locally", "unreachable"),
        ("refused", "unpaired_on_frame"),
        ("deadline", "timeout"),
        ("unknown_failure", "failed"),
        ("send_failed_frame", "failed"),
    ],
)
def test_classify_error(fixture: str, code: str) -> None:
    assert classify_error(FIXTURES[fixture]["stderr"]) == code


async def test_error_message_strips_prefix(fake: Fake) -> None:
    fake.write_config()
    fake.script(info=response("did_not_answer"))
    with pytest.raises(UnframeoError) as err:
        await fake.unframeo().info()
    assert err.value.code == "unreachable"
    assert str(err.value) == (
        'frame "frame1" did not answer: it may be switched off or off the network'
    )


# read_config


def test_read_config_missing(fake: Fake) -> None:
    assert fake.unframeo().read_config() == {
        "paired": False,
        "frames": [],
        "default_frame": None,
        "client_name": None,
    }


def test_read_config_one_frame_hides_private_key(fake: Fake) -> None:
    fake.write_config()
    config = fake.unframeo().read_config()
    assert config == {
        "paired": True,
        "frames": [
            {
                "name": "frame1",
                "peer_id": "0123456789abcdef",
                "paired_at": "2026-12-08T10:00:00Z",
            }
        ],
        "default_frame": "frame1",
        "client_name": "Home Assistant",
    }
    assert "synthetic-private-key" not in repr(config)


def test_read_config_frames_without_default(fake: Fake) -> None:
    data = dict(CONFIG_ONE_FRAME, default_frame="")
    data.pop("client_name")
    fake.write_config(data)
    config = fake.unframeo().read_config()
    assert config["default_frame"] is None
    assert config["client_name"] is None
    assert [f["name"] for f in config["frames"]] == ["frame1"]


def test_read_config_identity_without_frames(fake: Fake) -> None:
    fake.write_config({"private_key": "synthetic-private-key"})
    config = fake.unframeo().read_config()
    assert config["paired"] is True
    assert config["frames"] == []


@pytest.mark.parametrize("text", ["{not json", "[]", '{"frames": []}'])
def test_read_config_corrupt(fake: Fake, text: str) -> None:
    fake.write_config(text)
    with pytest.raises(UnframeoError) as err:
        fake.unframeo().read_config()
    assert err.value.code == "failed"
    assert "config" in str(err.value)


# Commands and argv


async def test_info_argv_and_result(fake: Fake) -> None:
    fake.write_config()
    fake.script(info=response("info_local"))
    info = await fake.unframeo(network="local", discover_seconds=3).info(frame="frame1")
    assert info.reached_over == "local"
    (call,) = fake.calls()
    assert call["argv"] == [
        "-config",
        str(fake.config_path),
        "-net",
        "local",
        "-discover",
        "3s",
        "-timeout",
        "2s",
        "-frame",
        "frame1",
        "-json",
        "info",
    ]


async def test_info_without_frame_has_no_frame_flag(fake: Fake) -> None:
    fake.write_config()
    fake.script(info=response("info_relay_minimal"))
    await fake.unframeo().info()
    (call,) = fake.calls()
    assert "-frame" not in call["argv"]
    assert call["argv"][-1] == "info"


async def test_send_argv_flags_before_command(fake: Fake, tmp_path: Path) -> None:
    fake.write_config()
    fake.script(send=response("send_ok"))
    photo = tmp_path / "photo.jpg"
    photo.write_bytes(b"\xff\xd8\xff")
    result = await fake.unframeo().send(
        photo, frame="frame1", caption="Hello there", fit=True
    )
    assert result == SendResult(id=1765190400123, frame="frame1")
    (call,) = fake.calls()
    assert call["argv"] == [
        "-config",
        str(fake.config_path),
        "-net",
        "auto",
        "-discover",
        "2s",
        "-timeout",
        "2s",
        "-frame",
        "frame1",
        "-json",
        "-caption",
        "Hello there",
        "-fit",
        "send",
        str(photo),
    ]


async def test_send_minimal_argv(fake: Fake, tmp_path: Path) -> None:
    fake.write_config()
    fake.script(send=response("send_ok"))
    photo = tmp_path / "photo.jpg"
    photo.write_bytes(b"\xff\xd8\xff")
    await fake.unframeo().send(photo)
    (call,) = fake.calls()
    for flag in ("-frame", "-caption", "-fit", "-id"):
        assert flag not in call["argv"]
    assert call["argv"][-3:] == ["-json", "send", str(photo)]


async def test_send_with_a_chosen_id(fake: Fake, tmp_path: Path) -> None:
    fake.write_config()
    fake.script(send=response("send_ok"))
    photo = tmp_path / "photo.jpg"
    photo.write_bytes(b"\xff\xd8\xff")
    await fake.unframeo().send(photo, photo_id=4503599627370497)
    (call,) = fake.calls()
    assert call["flags"]["-id"] == "4503599627370497"


async def test_send_exit_zero_without_id_is_an_error(
    fake: Fake, tmp_path: Path
) -> None:
    fake.write_config()
    fake.script(send=response("send_ok_no_id"))
    photo = tmp_path / "photo.jpg"
    photo.write_bytes(b"x")
    with pytest.raises(UnframeoError) as err:
        await fake.unframeo().send(photo)
    assert err.value.code == "failed"


async def test_send_failure_has_code(fake: Fake, tmp_path: Path) -> None:
    fake.write_config()
    fake.script(send=response("refused"))
    photo = tmp_path / "photo.jpg"
    photo.write_bytes(b"x")
    with pytest.raises(UnframeoError) as err:
        await fake.unframeo().send(photo)
    assert err.value.code == "unpaired_on_frame"


async def test_nonzero_exit_without_stderr_is_failed(fake: Fake) -> None:
    fake.write_config()
    fake.script(info={"exit": 3})
    with pytest.raises(UnframeoError) as err:
        await fake.unframeo().info()
    assert err.value.code == "failed"
    assert "3" in str(err.value)


async def test_non_utf8_output_is_tolerated(fake: Fake, tmp_path: Path) -> None:
    fake.write_config()
    fake.script(send=response("send_ok", stdout_hex="fffe0a"))
    photo = tmp_path / "photo.jpg"
    photo.write_bytes(b"x")
    result = await fake.unframeo().send(photo)
    assert result.id == 1765190400123


async def test_non_utf8_error_is_tolerated(fake: Fake) -> None:
    fake.write_config()
    fake.script(info={"exit": 1, "stderr_hex": "756e6672616d656f3a20ff0a"})
    with pytest.raises(UnframeoError) as err:
        await fake.unframeo().info()
    assert err.value.code == "failed"


@pytest.mark.parametrize("command", ["info", "send", "name", "forget"])
async def test_commands_need_a_config(fake: Fake, tmp_path: Path, command: str) -> None:
    unframeo = fake.unframeo()
    photo = tmp_path / "photo.jpg"
    photo.write_bytes(b"x")
    calls = {
        "info": lambda: unframeo.info(),
        "send": lambda: unframeo.send(photo),
        "name": lambda: unframeo.set_name("Home Assistant"),
        "forget": lambda: unframeo.forget("frame1"),
    }
    with pytest.raises(UnframeoError) as err:
        await calls[command]()
    assert err.value.code == "not_paired"
    assert fake.calls() == []


async def test_pair(fake: Fake) -> None:
    fake.script(pair=response("pair_ok", write_config=CONFIG_ONE_FRAME))
    frame = await fake.unframeo().pair("123456")
    assert frame == "frame1"
    (call,) = fake.calls()
    assert call["argv"] == [
        "-config",
        str(fake.config_path),
        "-net",
        "auto",
        "-discover",
        "2s",
        "-timeout",
        "2s",
        "pair",
        "123456",
    ]


async def test_pair_with_name(fake: Fake) -> None:
    fake.script(pair=response("pair_ok"))
    await fake.unframeo().pair("123456", name="kitchen")
    (call,) = fake.calls()
    assert call["argv"][-4:] == ["-frame", "kitchen", "pair", "123456"]


async def test_pair_bad_code(fake: Fake) -> None:
    fake.script(pair=response("pair_code_not_accepted"))
    with pytest.raises(UnframeoError) as err:
        await fake.unframeo().pair("000000")
    assert err.value.code == "bad_code"


async def test_set_name_has_no_connection_flags(fake: Fake) -> None:
    fake.write_config()
    fake.script(name=response("name_ok"))
    await fake.unframeo().set_name("Home Assistant")
    (call,) = fake.calls()
    assert call["argv"] == [
        "-config",
        str(fake.config_path),
        "name",
        "Home Assistant",
    ]


async def test_forget(fake: Fake) -> None:
    fake.write_config()
    fake.script(forget=response("forget_ok"))
    await fake.unframeo().forget("frame1")
    (call,) = fake.calls()
    assert call["argv"] == ["-config", str(fake.config_path), "forget", "frame1"]


async def test_discover_runs_without_config(fake: Fake) -> None:
    fake.script(discover=response("discover_found"))
    output = await fake.unframeo().discover()
    assert "192.168.1.50:41234" in output
    (call,) = fake.calls()
    assert call["argv"] == [
        "-config",
        str(fake.config_path),
        "-net",
        "auto",
        "-discover",
        "2s",
        "-timeout",
        "2s",
        "discover",
    ]


async def test_debug_log_masks_arguments(
    fake: Fake, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    fake.script(pair=response("pair_ok"))
    await fake.unframeo().pair("987654")
    assert "987654" not in caplog.text
    assert "pair" in caplog.text


# Lock, timeouts and cancellation


async def test_user_call_waits_for_running_command(fake: Fake) -> None:
    fake.write_config()
    fake.script(info=response("info_local", sleep=0.2))
    unframeo = fake.unframeo()
    first = asyncio.create_task(unframeo.info())
    await asyncio.sleep(0.05)
    assert unframeo.busy
    second = await unframeo.info(poll=False)
    assert second.frame == "frame1"
    await first
    assert not unframeo.busy


async def test_user_call_busy_after_lock_wait(fake: Fake) -> None:
    fake.write_config()
    fake.script(info=response("info_local", sleep=1.5))
    unframeo = fake.unframeo()
    first = asyncio.create_task(unframeo.info())
    await asyncio.sleep(0.05)
    with pytest.raises(UnframeoError) as err:
        await unframeo.set_name("x")
    assert err.value.code == "busy"
    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first


async def test_poll_gives_up_quickly(fake: Fake) -> None:
    fake.write_config()
    fake.script(info=response("info_local", sleep=1.5))
    unframeo = fake.unframeo()
    first = asyncio.create_task(unframeo.info())
    await asyncio.sleep(0.05)
    loop = asyncio.get_running_loop()
    start = loop.time()
    with pytest.raises(UnframeoError) as err:
        await unframeo.info(poll=True)
    assert err.value.code == "busy"
    assert loop.time() - start < FAST.user_lock_wait
    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first


async def test_timeout_kills_child(fake: Fake) -> None:
    fake.write_config()
    fake.script(info=response("info_local", sleep=30))
    timeouts = replace(FAST, info=0.2, kill_margin=0.2)
    unframeo = fake.unframeo(timeouts=timeouts)
    with pytest.raises(UnframeoError) as err:
        await unframeo.info()
    assert err.value.code == "timeout"
    (call,) = fake.calls()
    assert not _alive(call["pid"])
    assert not unframeo.busy


async def test_cancel_kills_child_before_releasing_lock(fake: Fake) -> None:
    fake.write_config()
    fake.script(info=response("info_local", sleep=30))
    unframeo = fake.unframeo()
    task = asyncio.create_task(unframeo.info())
    await asyncio.sleep(0.3)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    (call,) = fake.calls()
    assert not _alive(call["pid"])
    assert not unframeo.busy


async def test_shutdown_kills_running_child(fake: Fake) -> None:
    fake.write_config()
    fake.script(info=response("info_local", sleep=30))
    unframeo = fake.unframeo()
    task = asyncio.create_task(unframeo.info())
    await asyncio.sleep(0.3)
    await unframeo.shutdown()
    with pytest.raises((asyncio.CancelledError, UnframeoError)):
        await task
    (call,) = fake.calls()
    assert not _alive(call["pid"])
