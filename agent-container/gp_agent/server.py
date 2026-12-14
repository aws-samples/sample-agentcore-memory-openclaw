"""AgentCore Runtime HTTP contract: ``GET /ping`` and ``POST /invocations``.

A thin standard-library ``http.server`` (no web framework) around
:class:`gp_agent.runtime.AgentRuntime`. The container must listen on
``0.0.0.0:8080`` (AgentCore Runtime contract).
"""

from __future__ import annotations

import json
import logging
import os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Optional

from .bedrock import StrandsAgent
from .config import (
    DEFAULT_MODEL_ID,
    DEFAULT_PORT,
    DEFAULT_TIMEZONE,
    INVOCATIONS_PATH,
    MEMORY_ID_ENV,
    MODEL_ID_ENV,
    PING_PATH,
    USER_TIMEZONE_ENV,
    prompt_cache_enabled,
)
from .memory import AgentMemory
from .persona import load_base_persona
from .persona_mode import mode_store_from_env
from .runtime import AgentRuntime
from .scheduling import ReminderScheduler
from .state import StateStore

logger = logging.getLogger("gp_agent.server")
logging.basicConfig(level=os.environ.get("LOG_LEVEL", "INFO"))

_runtime: Optional[AgentRuntime] = None


def get_runtime() -> AgentRuntime:
    """Return the process-cached runtime, building it on first use."""
    global _runtime
    if _runtime is None:
        model_id = os.environ.get(MODEL_ID_ENV) or DEFAULT_MODEL_ID
        timezone_name = os.environ.get(USER_TIMEZONE_ENV) or DEFAULT_TIMEZONE
        _runtime = AgentRuntime(
            memory=AgentMemory(os.environ.get(MEMORY_ID_ENV, "")),
            agent=StrandsAgent(model_id, enable_prompt_cache=prompt_cache_enabled()),
            base_persona=load_base_persona(),
            model_id=model_id,
            scheduler=ReminderScheduler.from_env(timezone_name),
            upgraded_persona=load_base_persona(upgraded=True),
            mode_store=mode_store_from_env(),
            timezone_name=timezone_name,
            vault=_vault_client(),
            google=_google_auth(),
            state=StateStore.from_env(),
        )
    return _runtime


def _vault_client():
    """The store-only vault (``VAULT_STORE_FUNCTION``); ``None`` when unset."""
    function = os.environ.get("VAULT_STORE_FUNCTION")
    if not function:
        return None
    import boto3
    from botocore.config import Config

    from gp_privacy.vault import VaultClient

    return VaultClient(
        boto3.client("lambda", config=Config(read_timeout=20, retries={"max_attempts": 2})), function
    )


def _google_auth():
    """Google via AgentCore Identity; ``None`` unless fully configured."""
    names = ("GOOGLE_PROVIDER", "GOOGLE_WORKLOAD", "GOOGLE_RETURN_URL", "GOOGLE_CONNECT_URL", "STATE_TABLE")
    if not all(os.environ.get(n) for n in names):
        return None
    import boto3

    from .google import GoogleAuth

    return GoogleAuth(
        boto3.client("bedrock-agentcore"),
        workload_name=os.environ["GOOGLE_WORKLOAD"],
        provider_name=os.environ["GOOGLE_PROVIDER"],
        return_url=os.environ["GOOGLE_RETURN_URL"],
        connect_url=os.environ["GOOGLE_CONNECT_URL"],
        state=StateStore.from_env(),
    )


class RuntimeHandler(BaseHTTPRequestHandler):
    """Implements the AgentCore Runtime service contract."""

    server_version = "GpAgent/1.0"

    def _write_json(self, status: int, body: dict[str, Any]) -> None:
        payload = json.dumps(body).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def do_GET(self) -> None:  # noqa: N802
        if self.path.rstrip("/") == PING_PATH or self.path == "/":
            self._write_json(200, {"status": "Healthy"})
            return
        self._write_json(404, {"ok": False, "error": "NOT_FOUND"})

    def do_POST(self) -> None:  # noqa: N802
        if self.path.rstrip("/") != INVOCATIONS_PATH:
            self._write_json(404, {"ok": False, "error": "NOT_FOUND"})
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            length = 0
        raw = self.rfile.read(length) if length > 0 else b""
        try:
            payload = json.loads(raw) if raw else {}
            if not isinstance(payload, dict):
                raise ValueError("request body must be a JSON object")
        except ValueError:
            self._write_json(400, {"ok": False, "error": "INVALID_REQUEST"})
            return
        try:
            result = get_runtime().handle_invocation(payload)
        except Exception:  # noqa: BLE001 — never crash the container.
            logger.exception("Unhandled error while invoking the agent")
            self._write_json(500, {"ok": False, "error": "INTERNAL_ERROR"})
            return
        self._write_json(200, result)

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        # Request lines only (method + path); never bodies.
        logger.info("%s - %s", self.address_string(), format % args)


def main() -> None:
    """Serve the AgentCore Runtime contract on ``0.0.0.0:$PORT``."""
    port = int(os.environ.get("PORT", DEFAULT_PORT))
    # The AgentCore container contract requires binding all interfaces.
    server = ThreadingHTTPServer(("0.0.0.0", port), RuntimeHandler)  # nosec B104
    logger.info("gp-agent runtime listening on :%d", port)
    try:
        server.serve_forever()
    except KeyboardInterrupt:  # pragma: no cover
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
