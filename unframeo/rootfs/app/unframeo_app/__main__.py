"""Start the app: load state and options, serve the API, announce it."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
import json
import logging
import os
from pathlib import Path
import secrets
import signal
from typing import Any
import uuid

from aiohttp import ClientError, ClientSession, ClientTimeout, web

from .cli import Unframeo, UnframeoError
from .server import create_app

_LOGGER = logging.getLogger("unframeo_app")

DATA = Path("/data")
PORT = 8766
# Loopback for HA Core (host network too); the Supervisor bridge for Ingress.
# Never 0.0.0.0: the app is on the host network.
BIND_HOSTS = ("127.0.0.1", "172.30.32.1")
SUPERVISOR_URL = "http://supervisor"
DEFAULT_OPTIONS: dict[str, Any] = {
    "client_name": "Home Assistant",
    "network": "auto",
    "discover_seconds": 2,
    "log_level": "info",
}


@dataclass(frozen=True)
class State:
    token: str
    instance_id: str


def _read_or_create(path: Path, make: str) -> str:
    try:
        value = path.read_text().strip()
    except FileNotFoundError:
        value = ""
    if value:
        return value
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(make + "\n")
    os.chmod(path, 0o600)
    return make


def load_state(data_dir: Path) -> State:
    """The API token and instance id, created on first start."""
    return State(
        token=_read_or_create(data_dir / "api_token", secrets.token_urlsafe(32)),
        instance_id=_read_or_create(data_dir / "instance_id", uuid.uuid4().hex),
    )


def load_options(path: Path) -> dict[str, Any]:
    try:
        options = json.loads(path.read_text())
    except FileNotFoundError:
        options = {}
    return {**DEFAULT_OPTIONS, **options}


async def apply_client_name(unframeo: Unframeo, wanted: str) -> None:
    """Make the sender name on the frame match the option."""
    try:
        config = unframeo.read_config()
        if not config["paired"] or config["client_name"] == wanted:
            return
        await unframeo.set_name(wanted)
        _LOGGER.info("Sender name set to %r", wanted)
    except UnframeoError as err:
        _LOGGER.warning("Could not set the sender name: %s", err)


async def announce(
    session: ClientSession,
    supervisor_url: str,
    supervisor_token: str | None,
    *,
    token: str,
    instance_id: str,
) -> bool:
    """Offer the integration to Home Assistant through Supervisor discovery."""
    if not supervisor_token:
        _LOGGER.warning("No Supervisor token, so the integration is not announced")
        return False
    payload = {
        "service": "unframeo",
        "config": {
            "host": "127.0.0.1",
            "port": PORT,
            "token": token,
            "instance_id": instance_id,
        },
    }
    try:
        async with session.post(
            f"{supervisor_url.rstrip('/')}/discovery",
            json=payload,
            headers={"Authorization": f"Bearer {supervisor_token}"},
            timeout=ClientTimeout(total=30),
        ) as resp:
            if resp.status >= 400:
                _LOGGER.warning(
                    "Supervisor discovery refused the announcement (HTTP %s)",
                    resp.status,
                )
                return False
    except (ClientError, TimeoutError) as err:
        _LOGGER.warning("Supervisor discovery failed: %s", err)
        return False
    _LOGGER.info("Announced to Home Assistant")
    return True


async def run() -> None:
    options = load_options(DATA / "options.json")
    logging.basicConfig(
        level=str(options["log_level"]).upper(),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    state = load_state(DATA)
    unframeo = Unframeo(
        config_path=DATA / "unframeo" / "config.json",
        network=options["network"],
        discover_seconds=options["discover_seconds"],
    )
    await apply_client_name(unframeo, options["client_name"])

    app = create_app(
        unframeo=unframeo,
        token=state.token,
        instance_id=state.instance_id,
        version=os.environ.get("APP_VERSION", "dev"),
        client_name=options["client_name"],
    )
    runner = web.AppRunner(app, access_log=None)
    await runner.setup()
    for host in BIND_HOSTS:
        try:
            await web.TCPSite(runner, host, PORT).start()
            _LOGGER.info("Listening on %s:%s", host, PORT)
        except OSError as err:
            _LOGGER.error("Cannot listen on %s:%s: %s", host, PORT, err)

    async with ClientSession() as session:
        await announce(
            session,
            SUPERVISOR_URL,
            os.environ.get("SUPERVISOR_TOKEN"),
            token=state.token,
            instance_id=state.instance_id,
        )

    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, stop.set)
    await stop.wait()
    _LOGGER.info("Stopping")
    await unframeo.shutdown()
    await runner.cleanup()


if __name__ == "__main__":
    asyncio.run(run())
