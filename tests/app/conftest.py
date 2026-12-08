"""Fixtures for the app tests: a fake unframeo binary driven by scenarios."""

from __future__ import annotations

from dataclasses import dataclass
import json
import os
from pathlib import Path
import stat
from typing import Any

import pytest

from unframeo_app.cli import Timeouts, Unframeo

HERE = Path(__file__).parent
FIXTURES = json.loads((HERE.parent / "fixtures" / "unframeo_7f2a600.json").read_text())

# Short enough for tests, long enough not to be flaky.
FAST = Timeouts(
    send=2,
    info=2,
    pair=2,
    discover=2,
    local=2,
    kill_margin=1,
    user_lock_wait=0.5,
    poll_lock_wait=0.1,
)

CONFIG_ONE_FRAME = {
    "private_key": "synthetic-private-key",
    "client_name": "Home Assistant",
    "default_frame": "frame1",
    "frames": {
        "frame1": {
            "peer_id": "0123456789abcdef",
            "name": "frame1",
            "paired_at": "2026-12-08T10:00:00Z",
        }
    },
}


def response(name: str, **overrides: Any) -> dict[str, Any]:
    """A fixture response, minus its source note, with overrides."""
    data = {k: v for k, v in FIXTURES[name].items() if k != "source"}
    data.update(overrides)
    return data


@dataclass
class Fake:
    """Controls the fake binary and reads back what it was called with."""

    dir: Path
    binary: Path
    config_path: Path
    scenario_path: Path
    log_path: Path

    def script(self, **commands: dict[str, Any]) -> None:
        self.scenario_path.write_text(json.dumps(commands))

    def calls(self) -> list[dict[str, Any]]:
        if not self.log_path.exists():
            return []
        return [json.loads(line) for line in self.log_path.read_text().splitlines()]

    def write_config(self, data: dict[str, Any] | str = CONFIG_ONE_FRAME) -> None:
        self.config_path.parent.mkdir(parents=True, exist_ok=True)
        text = data if isinstance(data, str) else json.dumps(data)
        self.config_path.write_text(text)

    def unframeo(self, **kwargs: Any) -> Unframeo:
        kwargs.setdefault("timeouts", FAST)
        return Unframeo(binary=str(self.binary), config_path=self.config_path, **kwargs)


@pytest.fixture
def fake(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Fake:
    binary = HERE / "fake_unframeo.py"
    mode = os.stat(binary).st_mode
    if not mode & stat.S_IXUSR:
        os.chmod(binary, mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    f = Fake(
        dir=tmp_path,
        binary=binary,
        config_path=tmp_path / "data" / "unframeo" / "config.json",
        scenario_path=tmp_path / "scenario.json",
        log_path=tmp_path / "calls.log",
    )
    f.script()
    monkeypatch.setenv("FAKE_UNFRAMEO_SCENARIO", str(f.scenario_path))
    monkeypatch.setenv("FAKE_UNFRAMEO_LOG", str(f.log_path))
    return f
