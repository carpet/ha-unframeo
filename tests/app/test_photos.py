"""Tests for listing, hiding, showing and previewing photos, the chosen send
id and the unauthenticated instance id (PLAN.md 17). Written before the code."""

from __future__ import annotations

import dataclasses
from datetime import UTC, datetime
import os
from pathlib import Path
from typing import Any

from aiohttp import FormData
from aiohttp.test_utils import TestClient
from conftest import CONFIG_ONE_FRAME, FAST, FIXTURES, Fake, response
import pytest
from test_server import AUTH, INSTANCE_ID, TOKEN

from unframeo_app.cli import Photo, UnframeoError, parse_list
from unframeo_app.previews import PreviewCache
from unframeo_app.server import create_app

BIG_ID = 9007199254740993  # 2^53 + 1: a JavaScript number cannot hold it
PHONE_ID = -4611686018427387904
HA_ID = 1765190400123

TWO_FRAMES = {
    **CONFIG_ONE_FRAME,
    "default_frame": "",
    "frames": {
        "frame1": CONFIG_ONE_FRAME["frames"]["frame1"],
        "frame2": {
            "peer_id": "fedcba9876543210",
            "name": "frame2",
            "paired_at": "2026-12-08T10:00:00Z",
        },
    },
}


def fast(**extra: float) -> Any:
    return dataclasses.replace(
        FAST, **{"delete": 2, "list": 2, "visibility": 2, "preview": 2, **extra}
    )


@pytest.fixture
def make_client(fake: Fake, aiohttp_client: Any, tmp_path: Path):
    async def make(*, ingress: bool = False, **kwargs: Any) -> TestClient:
        kwargs.setdefault("unframeo", fake.unframeo(timeouts=fast()))
        app = create_app(
            token=TOKEN,
            instance_id=INSTANCE_ID,
            version="0.3.0",
            client_name="Home Assistant",
            ingress_ip="127.0.0.1" if ingress else "172.30.32.2",
            upload_dir=tmp_path / "uploads",
            preview_dir=tmp_path / "previews",
            **kwargs,
        )
        return await aiohttp_client(app)

    return make


# Parsing the list


def test_parse_list() -> None:
    photos = parse_list(FIXTURES["list_ok"]["stdout"])
    assert photos == [
        Photo(
            id=HA_ID,
            kind="photo",
            taken=datetime(2025, 12, 8, 10, 0, tzinfo=UTC),
            received=datetime(2025, 12, 8, 10, 40, 0, 500000, tzinfo=UTC),
            visible=True,
        ),
        Photo(
            id=PHONE_ID,
            kind="photo",
            taken=None,  # 0 means the frame has no capture date
            received=datetime(2025, 12, 6, 5, 46, 40, tzinfo=UTC),
            visible=False,
        ),
        Photo(
            id=BIG_ID,
            kind="video",
            taken=datetime(2025, 12, 7, 9, 33, 20, tzinfo=UTC),
            received=datetime(2025, 12, 7, 9, 33, 20, 1000, tzinfo=UTC),
            visible=True,
        ),
    ]


def test_photo_as_dict_gives_the_id_as_a_string() -> None:
    photo = parse_list(FIXTURES["list_ok"]["stdout"])[2]
    assert photo.as_dict() == {
        "id": str(BIG_ID),
        "kind": "video",
        "taken": "2025-12-07T09:33:20+00:00",
        "received": "2025-12-07T09:33:20.001000+00:00",
        "visible": True,
    }


@pytest.mark.parametrize("ms", [253402300800000, 2**63 - 1])
def test_parse_list_a_date_past_9999_is_no_date(ms: int) -> None:
    """One photo with a garbage date must not break the whole listing."""
    text = (
        f'[{{"media_id":"7","type":0,"kind":"photo","capture_date_ms":{ms},'
        f'"receive_date_ms":{ms},"is_visible":true}}]\n'
    )
    (photo,) = parse_list(text)
    assert photo.taken is None
    assert photo.received is None


def test_parse_list_empty() -> None:
    assert parse_list(FIXTURES["list_empty"]["stdout"]) == []


@pytest.mark.parametrize(
    "text",
    [
        "",
        "frame1 holds no photos.\n",
        "{}\n",
        "[1]\n",
        '[{"kind":"photo","capture_date_ms":0,"receive_date_ms":0,"is_visible":true}]\n',
        '[{"media_id":5,"kind":"photo","capture_date_ms":0,"receive_date_ms":0,'
        '"is_visible":true}]\n',
        '[{"media_id":"x","kind":"photo","capture_date_ms":0,"receive_date_ms":0,'
        '"is_visible":true}]\n',
        '[{"media_id":"9223372036854775808","kind":"photo","capture_date_ms":0,'
        '"receive_date_ms":0,"is_visible":true}]\n',
        '[{"media_id":"\u0661\u0662","kind":"photo","capture_date_ms":0,'
        '"receive_date_ms":0,"is_visible":true}]\n',
        '[{"media_id":"5","kind":"photo","capture_date_ms":"0","receive_date_ms":0,'
        '"is_visible":true}]\n',
        '[{"media_id":"5","kind":"photo","capture_date_ms":0,"receive_date_ms":0,'
        '"is_visible":"yes"}]\n',
        '[{"media_id":"5","kind":3,"capture_date_ms":0,"receive_date_ms":0,'
        '"is_visible":true}]\n',
    ],
    ids=[
        "empty",
        "text",
        "object",
        "not-objects",
        "no-id",
        "numeric-id",
        "non-digit-id",
        "id-over-int64",
        "non-ascii-digit-id",
        "string-date",
        "string-visible",
        "numeric-kind",
    ],
)
def test_parse_list_rejects_unexpected_output(text: str) -> None:
    with pytest.raises(UnframeoError) as err:
        parse_list(text)
    assert err.value.code == "failed"


# CLI commands


async def test_list_argv(fake: Fake) -> None:
    fake.write_config()
    fake.script(list=response("list_ok"))
    photos = await fake.unframeo(timeouts=fast()).list(frame="frame1")
    assert len(photos) == 3
    (call,) = fake.calls()
    assert call["command"] == "list"
    assert call["flags"]["-json"] is True
    assert call["flags"]["-frame"] == "frame1"
    assert call["flags"]["-timeout"] == "2s"


async def test_list_missing_permission(fake: Fake) -> None:
    fake.write_config()
    fake.script(list=response("list_missing_permission"))
    with pytest.raises(UnframeoError) as err:
        await fake.unframeo(timeouts=fast()).list()
    assert err.value.code == "missing_permission"
    assert "unframeo permission" not in str(err.value)


@pytest.mark.parametrize(
    ("command", "fixture", "visible"),
    [("hide", "hide_ok", False), ("show", "show_ok", True)],
)
async def test_hide_and_show(
    fake: Fake, command: str, fixture: str, visible: bool
) -> None:
    fake.write_config()
    fake.script(**{command: response(fixture)})
    unframeo = fake.unframeo(timeouts=fast())
    method = unframeo.show if visible else unframeo.hide
    assert await method([HA_ID, PHONE_ID], frame="frame1") == 2
    (call,) = fake.calls()
    assert call["command"] == command
    assert call["args"] == [str(HA_ID), str(PHONE_ID)]
    assert call["flags"]["-frame"] == "frame1"


async def test_hide_exit_zero_without_its_line_is_an_error(fake: Fake) -> None:
    fake.write_config()
    fake.script(hide={"exit": 0, "stdout": ""})
    with pytest.raises(UnframeoError) as err:
        await fake.unframeo(timeouts=fast()).hide([HA_ID])
    assert err.value.code == "failed"


async def test_hide_missing_permission(fake: Fake) -> None:
    fake.write_config()
    fake.script(hide=response("hide_missing_permission"))
    with pytest.raises(UnframeoError) as err:
        await fake.unframeo(timeouts=fast()).hide([HA_ID])
    assert err.value.code == "missing_permission"


async def test_previews_argv_and_files(fake: Fake, tmp_path: Path) -> None:
    fake.write_config()
    fake.script(get=response("get_preview_ok"))
    out = tmp_path / "out"
    out.mkdir()
    found = await fake.unframeo(timeouts=fast()).previews(
        [HA_ID, PHONE_ID], out, frame="frame1"
    )
    assert found == {
        HA_ID: out / "2025-12-08_100000_1765190400123_preview.jpg",
        PHONE_ID: out / "n4611686018427387904_preview.jpg",
    }
    (call,) = fake.calls()
    assert call["command"] == "get"
    assert call["args"] == [str(HA_ID), str(PHONE_ID)]
    assert call["flags"]["-size"] == "preview"
    assert call["flags"]["-out"] == str(out)


async def test_previews_partial_failure_keeps_what_arrived(
    fake: Fake, tmp_path: Path
) -> None:
    fake.write_config()
    fake.script(get=response("get_preview_partial"))
    out = tmp_path / "out"
    out.mkdir()
    found = await fake.unframeo(timeouts=fast()).previews([HA_ID, 42], out)
    assert list(found) == [HA_ID]


async def test_previews_timeout_keeps_what_arrived(fake: Fake, tmp_path: Path) -> None:
    """Slow photos can run the fetch out of time after others were saved."""
    fake.write_config()
    fake.script(
        get={
            "exit": 1,
            "stderr": "unframeo: photo 42: context deadline exceeded\n",
            "write_files": {"2025-12-08_100000_1765190400123_preview.jpg": "ff"},
        }
    )
    out = tmp_path / "out"
    out.mkdir()
    found = await fake.unframeo(timeouts=fast()).previews([HA_ID, 42], out)
    assert list(found) == [HA_ID]


async def test_previews_timeout_with_nothing_is_a_timeout(
    fake: Fake, tmp_path: Path
) -> None:
    fake.write_config()
    fake.script(
        get={"exit": 1, "stderr": "unframeo: photo 42: context deadline exceeded\n"}
    )
    out = tmp_path / "out"
    out.mkdir()
    with pytest.raises(UnframeoError) as raised:
        await fake.unframeo(timeouts=fast()).previews([42], out)
    assert raised.value.code == "timeout"


async def test_previews_nothing_fetched_is_an_error(fake: Fake, tmp_path: Path) -> None:
    fake.write_config()
    fake.script(get=response("get_preview_none"))
    out = tmp_path / "out"
    out.mkdir()
    with pytest.raises(UnframeoError):
        await fake.unframeo(timeouts=fast()).previews([42], out)


async def test_previews_ignore_files_for_ids_not_asked_for(
    fake: Fake, tmp_path: Path
) -> None:
    fake.write_config()
    fake.script(
        get={"exit": 0, "write_files": {"7_preview.jpg": "ff", "notes.txt": "00"}}
    )
    out = tmp_path / "out"
    out.mkdir()
    assert await fake.unframeo(timeouts=fast()).previews([8], out) == {}


# The preview cache


def _file(path: Path, size: int = 10) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"x" * size)
    return path


def test_cache_add_and_get(tmp_path: Path) -> None:
    cache = PreviewCache(tmp_path / "cache")
    stored = cache.add("frame1", PHONE_ID, _file(tmp_path / "in" / "a_preview.jpg"))
    assert stored.exists()
    assert cache.get("frame1", PHONE_ID) == stored
    assert cache.get("frame2", PHONE_ID) is None  # ids are per frame
    assert cache.get("frame1", 1) is None


def test_cache_frame_names_do_not_escape_the_cache(tmp_path: Path) -> None:
    cache = PreviewCache(tmp_path / "cache")
    stored = cache.add("../../etc", 1, _file(tmp_path / "in" / "a.jpg"))
    assert (tmp_path / "cache") in stored.parents


def test_cache_evicts_least_recently_used_by_count(tmp_path: Path) -> None:
    cache = PreviewCache(tmp_path / "cache", max_files=2)
    for i in (1, 2):
        cache.add("frame1", i, _file(tmp_path / "in" / f"{i}.jpg"))
        os.utime(cache.get("frame1", i), (1000 + i, 1000 + i))
    cache.get("frame1", 1)  # used, so 2 is now the oldest
    cache.add("frame1", 3, _file(tmp_path / "in" / "3.jpg"))
    assert cache.get("frame1", 2) is None
    assert cache.get("frame1", 1) is not None
    assert cache.get("frame1", 3) is not None


def test_cache_evicts_by_size(tmp_path: Path) -> None:
    cache = PreviewCache(tmp_path / "cache", max_bytes=25)
    for i in (1, 2, 3):
        cache.add("frame1", i, _file(tmp_path / "in" / f"{i}.jpg", size=10))
        os.utime(cache.get("frame1", i), (1000 + i, 1000 + i))
    assert cache.get("frame1", 1) is None
    assert cache.get("frame1", 3) is not None


def test_cache_ignores_work_dirs_under_its_root(tmp_path: Path) -> None:
    """Fetches download into a work dir under the root: those files are not
    cached yet, so they neither count nor get evicted."""
    cache = PreviewCache(tmp_path / "cache", max_files=2)
    cache.add("frame1", 1, _file(tmp_path / "in" / "1.jpg"))
    os.utime(cache.get("frame1", 1), (1000, 1000))
    work = [_file(cache.root / "get-abc" / f"{i}_preview.jpg") for i in range(3)]
    cache.add("frame1", 2, _file(tmp_path / "in" / "2.jpg"))
    assert cache.get("frame1", 1) is not None
    assert all(w.exists() for w in work)


def test_cache_keep_only(tmp_path: Path) -> None:
    cache = PreviewCache(tmp_path / "cache")
    for i in (1, 2):
        cache.add("frame1", i, _file(tmp_path / "in" / f"{i}.jpg"))
    cache.add("frame2", 1, _file(tmp_path / "in" / "f2.jpg"))
    cache.keep_only("frame1", {2})
    assert cache.get("frame1", 1) is None
    assert cache.get("frame1", 2) is not None
    assert cache.get("frame2", 1) is not None


# /api/photos


async def test_photos(make_client, fake: Fake) -> None:
    fake.write_config()
    fake.script(list=response("list_ok"))
    client = await make_client()
    resp = await client.get("/api/photos", params={"frame": "frame1"}, headers=AUTH)
    assert resp.status == 200
    body = await resp.json()
    assert body["frame"] == "frame1"
    assert [p["id"] for p in body["photos"]] == [str(HA_ID), str(PHONE_ID), str(BIG_ID)]
    assert body["photos"][1]["visible"] is False


async def test_photos_default_frame(make_client, fake: Fake) -> None:
    fake.write_config()
    fake.script(list=response("list_empty"))
    client = await make_client()
    resp = await client.get("/api/photos", headers=AUTH)
    assert await resp.json() == {"frame": "frame1", "photos": []}
    assert "-frame" not in fake.calls()[0]["flags"]


async def test_photos_needs_the_token(make_client, fake: Fake) -> None:
    fake.write_config()
    client = await make_client()
    resp = await client.get("/api/photos")
    assert resp.status == 401
    assert fake.calls() == []


async def test_photos_missing_permission(make_client, fake: Fake) -> None:
    fake.write_config()
    fake.script(list=response("list_missing_permission"))
    client = await make_client()
    resp = await client.get("/api/photos", headers=AUTH)
    assert resp.status == 403
    assert (await resp.json())["code"] == "missing_permission"


async def test_photos_prunes_previews_of_photos_gone(
    make_client, fake: Fake, tmp_path: Path
) -> None:
    fake.write_config()
    fake.script(list=response("list_ok"))
    cache = PreviewCache(tmp_path / "previews")
    cache.add("frame1", 777, _file(tmp_path / "in" / "777.jpg"))
    cache.add("frame1", HA_ID, _file(tmp_path / "in" / "ha.jpg"))
    client = await make_client()
    await client.get("/api/photos", headers=AUTH)
    assert cache.get("frame1", 777) is None
    assert cache.get("frame1", HA_ID) is not None


# /api/hide and /api/show


@pytest.mark.parametrize(
    ("path", "command", "fixture"),
    [("/api/hide", "hide", "hide_ok"), ("/api/show", "show", "show_ok")],
)
async def test_hide_and_show_endpoints(
    make_client, fake: Fake, path: str, command: str, fixture: str
) -> None:
    fake.write_config()
    fake.script(**{command: response(fixture)})
    client = await make_client()
    resp = await client.post(
        path, json={"ids": [HA_ID, str(BIG_ID)], "frame": "frame1"}, headers=AUTH
    )
    assert resp.status == 200
    assert await resp.json() == {"requested": 2, "frame": "frame1"}
    assert fake.calls()[0]["args"] == [str(HA_ID), str(BIG_ID)]


@pytest.mark.parametrize(
    "ids",
    [
        [],
        [0],
        [True],
        [1.5],
        ["1.5"],
        ["abc"],
        [" 5"],
        [str(2**63)],
        list(range(1, 102)),
    ],
    ids=[
        "empty",
        "zero",
        "bool",
        "float",
        "float-string",
        "letters",
        "padded",
        "over-int64",
        "too-many",
    ],
)
async def test_hide_rejects_bad_ids(make_client, fake: Fake, ids: list) -> None:
    fake.write_config()
    client = await make_client()
    resp = await client.post("/api/hide", json={"ids": ids}, headers=AUTH)
    assert resp.status == 400
    assert fake.calls() == []


async def test_hide_missing_permission_updates_the_cache(
    make_client, fake: Fake
) -> None:
    fake.write_config()
    fake.script(hide=response("hide_missing_permission"))
    client = await make_client()
    resp = await client.post("/api/hide", json={"ids": [HA_ID]}, headers=AUTH)
    assert resp.status == 403
    status = await (await client.get("/api/status", headers=AUTH)).json()
    assert status["frames"][0]["may_manage"] is False


async def test_delete_accepts_string_ids(make_client, fake: Fake) -> None:
    fake.write_config()
    fake.script(delete=response("delete_ok"))
    client = await make_client()
    resp = await client.post(
        "/api/delete", json={"ids": [str(BIG_ID), "-5"]}, headers=AUTH
    )
    assert resp.status == 200
    assert fake.calls()[0]["args"] == [str(BIG_ID), "-5"]


# /api/previews and /api/photos/{id}/preview


async def test_previews_fetch_cache_and_serve(make_client, fake: Fake) -> None:
    fake.write_config()
    fake.script(get=response("get_preview_ok"))
    client = await make_client(ingress=True)
    resp = await client.post("/api/previews", json={"ids": [str(HA_ID), str(PHONE_ID)]})
    assert resp.status == 200
    body = await resp.json()
    assert body == {"frame": "frame1", "available": [str(HA_ID), str(PHONE_ID)]}

    img = await client.get(f"/api/photos/{PHONE_ID}/preview")
    assert img.status == 200
    assert img.content_type == "image/jpeg"
    assert await img.read() == bytes.fromhex("ffd8ffe1")

    # Cached: a second request does not run unframeo again.
    resp = await client.post("/api/previews", json={"ids": [str(HA_ID)]})
    assert (await resp.json())["available"] == [str(HA_ID)]
    assert len(fake.calls()) == 1


async def test_previews_use_a_fresh_temp_dir_and_remove_it(
    make_client, fake: Fake, tmp_path: Path
) -> None:
    fake.write_config()
    fake.script(get=response("get_preview_ok"))
    client = await make_client(ingress=True)
    for _ in range(2):
        await client.post("/api/previews", json={"ids": [str(HA_ID), str(PHONE_ID)]})
        fake.script(get=response("get_preview_ok"))
        PreviewCache(tmp_path / "previews").keep_only("frame1", set())
    outs = [c["flags"]["-out"] for c in fake.calls()]
    assert len(set(outs)) == 2
    assert not any(Path(o).exists() for o in outs)


async def test_previews_partial(make_client, fake: Fake) -> None:
    fake.write_config()
    fake.script(get=response("get_preview_partial"))
    client = await make_client(ingress=True)
    resp = await client.post("/api/previews", json={"ids": [str(HA_ID), "42"]})
    assert (await resp.json())["available"] == [str(HA_ID)]
    missing = await client.get("/api/photos/42/preview")
    assert missing.status == 404


@pytest.mark.parametrize(
    ("method", "path", "body"),
    [
        ("post", "/api/previews", {"ids": ["1"]}),
        ("get", f"/api/photos/{HA_ID}/preview", None),
    ],
)
async def test_previews_are_ingress_only(
    make_client, fake: Fake, method: str, path: str, body: Any
) -> None:
    fake.write_config()
    client = await make_client()
    resp = await getattr(client, method)(path, json=body, headers=AUTH)
    assert resp.status == 403
    assert (await resp.json())["code"] == "ingress_only"
    assert fake.calls() == []


async def test_previews_at_most_20_ids(make_client, fake: Fake) -> None:
    fake.write_config()
    client = await make_client(ingress=True)
    resp = await client.post(
        "/api/previews", json={"ids": [str(i) for i in range(1, 22)]}
    )
    assert resp.status == 400
    assert fake.calls() == []


async def test_previews_need_a_frame_when_several_are_paired(
    make_client, fake: Fake
) -> None:
    fake.write_config(TWO_FRAMES)
    client = await make_client(ingress=True)
    resp = await client.post("/api/previews", json={"ids": ["1"]})
    assert resp.status == 400
    assert fake.calls() == []


@pytest.mark.parametrize("photo_id", ["abc", "0", "1.5", str(2**63)])
async def test_preview_bad_id(make_client, fake: Fake, photo_id: str) -> None:
    fake.write_config()
    client = await make_client(ingress=True)
    resp = await client.get(f"/api/photos/{photo_id}/preview")
    assert resp.status == 400


# Send with a chosen id


def _photo(**fields: str) -> FormData:
    form = FormData()
    for key, value in fields.items():
        form.add_field(key, value)
    form.add_field("file", b"\xff\xd8\xff", filename="a.jpg", content_type="image/jpeg")
    return form


async def test_send_passes_the_id(make_client, fake: Fake) -> None:
    fake.write_config()
    fake.script(send=response("send_ok"))
    client = await make_client()
    resp = await client.post(
        "/api/send", data=_photo(id="4503599627370497"), headers=AUTH
    )
    assert resp.status == 200
    assert fake.calls()[0]["flags"]["-id"] == "4503599627370497"


@pytest.mark.parametrize("value", ["0", "abc", "1.5", str(2**63), "-1x"])
async def test_send_rejects_a_bad_id(make_client, fake: Fake, value: str) -> None:
    fake.write_config()
    client = await make_client()
    resp = await client.post("/api/send", data=_photo(id=value), headers=AUTH)
    assert resp.status == 400
    assert fake.calls() == []


# /api/instance


async def test_instance_needs_no_token(make_client) -> None:
    client = await make_client()
    resp = await client.get("/api/instance")
    assert resp.status == 200
    assert await resp.json() == {"instance_id": INSTANCE_ID}


async def test_status_still_needs_the_token(make_client) -> None:
    client = await make_client()
    resp = await client.get("/api/status")
    assert resp.status == 401


# photos_changed in /api/status (PLAN.md 21)


@pytest.mark.parametrize(
    ("path", "command", "fixture"),
    [
        ("/api/delete", "delete", "delete_ok"),
        ("/api/hide", "hide", "hide_ok"),
        ("/api/show", "show", "show_ok"),
    ],
)
async def test_page_changes_set_photos_changed(
    make_client, fake: Fake, path: str, command: str, fixture: str
) -> None:
    fake.write_config()
    fake.script(**{command: response(fixture)})
    client = await make_client(ingress=True)
    before = await (await client.get("/api/status")).json()
    assert before["photos_changed"] is None
    start = datetime.now(UTC)
    resp = await client.post(path, json={"ids": [HA_ID]})
    assert resp.status == 200
    after = await (await client.get("/api/status")).json()
    changed = datetime.fromisoformat(after["photos_changed"])
    assert changed.tzinfo is not None
    assert start <= changed <= datetime.now(UTC)


async def test_failed_page_change_sets_photos_changed(make_client, fake: Fake) -> None:
    fake.write_config()
    fake.script(hide=response("hide_missing_permission"))
    client = await make_client(ingress=True)
    resp = await client.post("/api/hide", json={"ids": [HA_ID]})
    assert resp.status == 403
    status = await (await client.get("/api/status")).json()
    assert status["photos_changed"] is not None


async def test_each_page_change_gives_a_new_value(make_client, fake: Fake) -> None:
    fake.write_config()
    fake.script(hide=response("hide_ok"))
    client = await make_client(ingress=True)
    values = []
    for _ in range(2):
        await client.post("/api/hide", json={"ids": [HA_ID]})
        values.append(
            (await (await client.get("/api/status")).json())["photos_changed"]
        )
    assert values[0] != values[1]


async def test_integration_changes_leave_photos_changed(
    make_client, fake: Fake
) -> None:
    fake.write_config()
    fake.script(delete=response("delete_ok"), hide=response("hide_ok"))
    client = await make_client()
    for path in ("/api/delete", "/api/hide"):
        resp = await client.post(path, json={"ids": [HA_ID]}, headers=AUTH)
        assert resp.status == 200
    status = await (await client.get("/api/status", headers=AUTH)).json()
    assert status["photos_changed"] is None


async def test_rejected_page_request_leaves_photos_changed(
    make_client, fake: Fake
) -> None:
    fake.write_config()
    client = await make_client(ingress=True)
    resp = await client.post("/api/hide", json={"ids": []})
    assert resp.status == 400
    status = await (await client.get("/api/status")).json()
    assert status["photos_changed"] is None
