"""Client for the signal-cli REST API sidecar (bbernhard/signal-cli-rest-api).

The sidecar listens on localhost only (same task network namespace; the
security group allows no inbound traffic). It runs in json-rpc mode, where
incoming messages are streamed over a websocket.
"""

from __future__ import annotations

import base64
import json
import logging
import urllib.error
import urllib.request
from typing import Any, Iterator, Optional
from urllib.parse import quote

from websockets.sync.client import connect

logger = logging.getLogger("relay.signal")


class SignalApiError(RuntimeError):
    pass


def parse_accounts(data: Any) -> list[str]:
    """Account numbers from ``/v1/accounts``.

    Older releases return ``["+1555..."]``; 0.14.x returns
    ``[{"number": "+1555...", "aci": "..."}]``.
    """
    if not isinstance(data, list):
        return []
    numbers = []
    for item in data:
        number = item.get("number") if isinstance(item, dict) else item
        if isinstance(number, str) and number.startswith("+"):
            numbers.append(number)
    return numbers


class SignalApi:
    def __init__(self, base_url: str = "http://127.0.0.1:8080", timeout: float = 30.0) -> None:
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout

    # -- HTTP ----------------------------------------------------------------
    def _request(self, method: str, path: str, body: Optional[dict[str, Any]] = None) -> tuple[int, bytes]:
        data = json.dumps(body).encode() if body is not None else None
        request = urllib.request.Request(
            self.base_url + path,
            data=data,
            method=method,
            headers={"Content-Type": "application/json"} if data is not None else {},
        )
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:  # nosec B310 (localhost)
                return response.status, response.read()
        except urllib.error.HTTPError as exc:
            # The error body can echo request fields; keep only the status.
            endpoint = path.split("?")[0].split("/")[2] if path.count("/") > 1 else path
            raise SignalApiError(f"{method} {endpoint} -> HTTP {exc.code}") from None
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise SignalApiError(f"{method} request failed: {type(exc).__name__}") from None

    def healthy(self) -> bool:
        try:
            status, _ = self._request("GET", "/v1/health")
            return status in (200, 204)
        except SignalApiError:
            return False

    def accounts(self) -> list[str]:
        _, body = self._request("GET", "/v1/accounts")
        return parse_accounts(json.loads(body or b"[]"))

    def send(self, account: str, recipient: str, text: str, *, styled: bool = True) -> Optional[int]:
        """Send a message; returns its Signal timestamp (needed to delete it)."""
        body: dict[str, Any] = {"number": account, "recipients": [recipient], "message": text}
        if styled:
            body["text_mode"] = "styled"
        _, raw = self._request("POST", "/v2/send", body)
        try:
            return int(json.loads(raw or b"{}").get("timestamp"))
        except (ValueError, TypeError, AttributeError):
            return None

    def remote_delete(self, account: str, recipient: str, timestamp: int) -> None:
        """Delete a message the bot sent, for everyone in the chat."""
        self._request("DELETE", f"/v1/remote-delete/{quote(account)}",
                      {"recipient": recipient, "timestamp": timestamp})

    def typing(self, account: str, recipient: str) -> None:
        try:
            self._request("PUT", f"/v1/typing-indicator/{quote(account)}", {"recipient": recipient})
        except SignalApiError:
            pass  # cosmetic

    def attachment_base64(self, attachment_id: str) -> str:
        _, body = self._request("GET", f"/v1/attachments/{quote(attachment_id, safe='')}")
        return base64.b64encode(body).decode()

    def lookup(self, account: str, numbers: list[str]) -> None:
        """Look numbers up in Signal's directory.

        This records each number's account UUID in signal-cli, so messages from
        people who hide their number still arrive with ``sourceNumber`` set.
        """
        if not numbers:
            return
        query = "&".join(f"numbers={quote(n)}" for n in numbers)
        try:
            self._request("GET", f"/v1/search/{quote(account)}?{query}")
        except SignalApiError as exc:
            logger.warning("Directory lookup failed: %s", exc)

    def set_profile_name(self, account: str, name: str) -> None:
        try:
            self._request("PUT", f"/v1/profiles/{quote(account)}", {"name": name})
        except SignalApiError as exc:
            logger.warning("Setting the profile name failed: %s", exc)

    # -- Websocket -------------------------------------------------------------
    def receive(self, account: str, *, idle_timeout: float = 90.0) -> Iterator[dict[str, Any]]:
        """Yield incoming events until the socket closes or goes idle.

        Yields ``{}`` after ``idle_timeout`` seconds without a frame (a tick
        that proves the socket is alive). Non-JSON frames are skipped. Raises
        on disconnect so the caller can reconnect.
        """
        url = self.base_url.replace("http", "ws", 1) + f"/v1/receive/{quote(account)}"
        with connect(url, open_timeout=15, ping_interval=30, ping_timeout=30, max_size=2**22) as socket:
            logger.info("Connected to the Signal receive stream")
            yield {}  # connected: lets the caller mark the stream alive right away
            while True:
                try:
                    frame = socket.recv(timeout=idle_timeout)
                except TimeoutError:
                    yield {}  # heartbeat tick: still connected, nothing received
                    continue
                try:
                    event = json.loads(frame)
                except ValueError:
                    continue
                if isinstance(event, dict):
                    yield event
