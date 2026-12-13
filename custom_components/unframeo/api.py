"""Client for the unframeo app's HTTP API. No Home Assistant imports."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
import logging
from typing import Any

from aiohttp import ClientError, ClientSession, ClientTimeout, FormData

_LOGGER = logging.getLogger(__name__)

# The app waits for its lock (120 s for a send, 5 s for an info poll), runs
# the command with its own timeout, and kills it 30 s after that. 20 s more
# covers the HTTP round trip. These mirror the app's Timeouts.
KILL_MARGIN = 30
SLACK = 20
SEND_TIMEOUT = 120 + 600 + KILL_MARGIN + SLACK
INFO_TIMEOUT = 5 + 60 + KILL_MARGIN + SLACK
DELETE_TIMEOUT = 120 + 180 + KILL_MARGIN + SLACK
STATUS_TIMEOUT = 30
MAX_RETRY_AFTER = 30


class UnframeoApiError(Exception):
    """The app refused or failed a request. `code` is the app's error code."""

    def __init__(self, code: str, message: str, retry_after: float | None = None):
        super().__init__(message)
        self.code = code
        self.retry_after = retry_after


class CannotConnect(UnframeoApiError):
    def __init__(self, message: str) -> None:
        super().__init__("cannot_connect", message)


class InvalidAuth(UnframeoApiError):
    def __init__(self, message: str) -> None:
        super().__init__("unauthorised", message)


class UnframeoApi:
    def __init__(self, session: ClientSession, url: str, token: str) -> None:
        self._session = session
        self._url = url.rstrip("/")
        self._token = token

    async def status(self) -> dict[str, Any]:
        return await self._request("GET", "/api/status", timeout=STATUS_TIMEOUT)

    async def info(self, frame: str | None = None) -> dict[str, Any]:
        params = {"frame": frame} if frame else None
        return await self._request(
            "GET", "/api/info", params=params, timeout=INFO_TIMEOUT
        )

    async def send(
        self,
        data: bytes,
        *,
        filename: str,
        content_type: str,
        taken_ms: int | None = None,
        caption: str | None = None,
        fit: bool = False,
        frame: str | None = None,
    ) -> dict[str, Any]:
        def form() -> FormData:
            f = FormData()
            if taken_ms is not None:
                f.add_field("taken", str(taken_ms))
            if caption:
                f.add_field("caption", caption)
            if fit:
                f.add_field("fit", "true")
            if frame:
                f.add_field("frame", frame)
            f.add_field("file", data, filename=filename, content_type=content_type)
            return f

        return await self._once_more_if_busy(
            "send",
            lambda: self._request(
                "POST", "/api/send", data=form(), timeout=SEND_TIMEOUT
            ),
        )

    async def delete(self, ids: list[int], frame: str | None = None) -> dict[str, Any]:
        """Delete photos. Retried once when the app is busy, never after a
        timeout: the frame may already have deleted them."""
        body: dict[str, Any] = {"ids": ids}
        if frame:
            body["frame"] = frame
        return await self._once_more_if_busy(
            "delete",
            lambda: self._request(
                "POST", "/api/delete", json=body, timeout=DELETE_TIMEOUT
            ),
        )

    async def _once_more_if_busy(
        self, what: str, request: Callable[[], Awaitable[dict[str, Any]]]
    ) -> dict[str, Any]:
        try:
            return await request()
        except UnframeoApiError as err:
            if err.code != "busy":
                raise
            retry_after = 5 if err.retry_after is None else err.retry_after
            delay = min(retry_after, MAX_RETRY_AFTER)
            _LOGGER.debug("App busy, retrying the %s in %s s", what, delay)
            await asyncio.sleep(delay)
            return await request()

    async def _request(
        self, method: str, path: str, *, timeout: float, **kwargs: Any
    ) -> dict[str, Any]:
        headers = {"Authorization": f"Bearer {self._token}"}
        try:
            async with self._session.request(
                method,
                self._url + path,
                headers=headers,
                timeout=ClientTimeout(total=timeout),
                **kwargs,
            ) as resp:
                try:
                    body = await resp.json(content_type=None)
                except ValueError:
                    body = None
                if resp.status < 400 and isinstance(body, dict):
                    return body
                if not isinstance(body, dict):
                    body = {}
                message = body.get("error") or f"HTTP {resp.status}"
                if resp.status == 401:
                    raise InvalidAuth(message)
                retry_after = None
                if "Retry-After" in resp.headers:
                    try:
                        retry_after = float(resp.headers["Retry-After"])
                    except ValueError:
                        retry_after = None
                raise UnframeoApiError(
                    body.get("code") or "failed", message, retry_after
                )
        except TimeoutError as err:
            raise UnframeoApiError("timeout", "the app did not answer in time") from err
        except ClientError as err:
            raise CannotConnect(f"cannot reach the app: {err}") from err
