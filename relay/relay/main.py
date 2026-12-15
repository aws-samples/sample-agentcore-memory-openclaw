"""The Signal relay: Signal <-> AgentCore Runtime, plus reminder delivery.

Threads:

- receiver:  the signal-cli websocket -> an in-memory queue
- worker:    one message at a time: allowlist check, images, invoke Andy,
             send the reply (in order, so a conversation never interleaves)
- outbound:  the SQS reminder queue -> Signal
- heartbeat: a CloudWatch metric each minute while Signal is connected; the
             stack alarms when it stops (task down, Spot capacity gone, ...)

Any thread dying stops the process, and ECS replaces the task.

Message text and phone numbers are never logged.
"""

from __future__ import annotations

import json
import logging
import os
import queue
import re
import signal
import sys
import threading
import time
from collections import deque
from typing import Any, Callable, Optional

from gp_privacy.vault import VaultClient, redact_and_store

from .core import (
    REVEAL_DELETE_SECONDS,
    Allowlist,
    InboundMessage,
    build_payload,
    format_vault_reply,
    local_now,
    parse_envelope,
    parse_vault_command,
    reply_notices,
    reply_text,
    sender_key,
    session_id_for,
    to_signal_styled,
    usable_images,
)
from .signal_api import SignalApi, SignalApiError

logger = logging.getLogger("relay")

HEARTBEAT_NAMESPACE = "GpAgent/Relay"
HEARTBEAT_SECONDS = 60
ALLOWLIST_REFRESH_SECONDS = 60
STALE_SOCKET_SECONDS = 240


class Relay:
    def __init__(
        self,
        *,
        signal_api: SignalApi,
        agentcore: Any,
        sqs: Any,
        cloudwatch: Any,
        load_allowlist: Callable[[], Allowlist],
        runtime_arn: str,
        queue_url: str,
        stack_name: str,
        timezone_name: str,
        account: Optional[str] = None,
        profile_name: str = "Andy",
        vault_store: Optional[VaultClient] = None,
        vault_admin: Optional[VaultClient] = None,
        pending_deletes_path: Optional[str] = None,
    ) -> None:
        self.api = signal_api
        self.agentcore = agentcore
        self.sqs = sqs
        self.cloudwatch = cloudwatch
        self._load_allowlist = load_allowlist
        self.runtime_arn = runtime_arn
        self.queue_url = queue_url
        self.stack_name = stack_name
        self.timezone_name = timezone_name
        self.account = account
        self.profile_name = profile_name
        self.vault_store = vault_store
        self.vault_admin = vault_admin
        self.allowlist = Allowlist()
        self._allowlist_loaded = False
        self.inbound: "queue.Queue[dict[str, Any]]" = queue.Queue(maxsize=200)
        self.last_socket_activity = 0.0
        self.stop = threading.Event()
        self._recent: deque[tuple[str, int]] = deque(maxlen=200)
        # Revealed vault values still to delete, saved to a file (on the
        # encrypted Signal volume) so a restart doesn't leave one in the chat.
        self.pending_deletes_path = pending_deletes_path
        self._pending_deletes: list[dict[str, Any]] = []
        self._pending_lock = threading.Lock()

    # -- setup -------------------------------------------------------------------
    def wait_for_account(self, timeout: float = 300.0) -> str:
        deadline = time.monotonic() + timeout
        while not self.stop.is_set():
            try:
                accounts = self.api.accounts()
                if self.account and self.account in accounts:
                    return self.account
                if accounts:
                    if len(accounts) > 1:
                        logger.warning("Several Signal accounts registered; using the first")
                    return accounts[0]
            except (SignalApiError, ValueError) as exc:
                logger.info("Waiting for signal-cli: %s", exc)
            if time.monotonic() > deadline:
                raise RuntimeError("No registered Signal account found")
            time.sleep(5)
        raise RuntimeError("stopped")

    def refresh_allowlist(self) -> None:
        try:
            fresh = self._load_allowlist()
        except Exception as exc:  # noqa: BLE001
            logger.warning("Could not load the allowlist (%s); keeping the previous one", type(exc).__name__)
            return
        first = not self._allowlist_loaded
        self._allowlist_loaded = True
        if first or fresh.by_sender != self.allowlist.by_sender:
            self.allowlist = fresh
            if len(fresh):
                logger.info("Allowlist loaded: %d sender(s)", len(fresh))
                if self.account:
                    self.api.lookup(self.account, fresh.numbers())
            else:
                logger.warning("Allowlist is empty: every message will be ignored")

    # -- inbound -------------------------------------------------------------------
    def receiver_loop(self) -> None:
        backoff = 2.0
        while not self.stop.is_set():
            try:
                for event in self.api.receive(self.account):
                    self.last_socket_activity = time.monotonic()
                    backoff = 2.0
                    if event:
                        self.inbound.put(event, timeout=30)
                    if self.stop.is_set():
                        return
            except Exception as exc:  # noqa: BLE001 — reconnect on anything
                logger.warning("Signal receive stream dropped (%s); reconnecting", type(exc).__name__)
            self.stop.wait(backoff)
            backoff = min(backoff * 2, 60.0)

    def worker_loop(self) -> None:
        while not self.stop.is_set():
            try:
                event = self.inbound.get(timeout=1)
            except queue.Empty:
                continue
            try:
                self.handle_event(event)
            except Exception:  # noqa: BLE001 — one bad message must not stop the relay
                logger.exception("Failed to handle an incoming message")

    def handle_event(self, event: dict[str, Any]) -> None:
        message, reason = parse_envelope(event, self.allowlist)
        if message is None:
            if reason.startswith("sender-not-allowed"):
                logger.info("Ignored a message: %s", reason)
            return
        key = (message.reply_to, message.timestamp)
        if key in self._recent:
            return
        self._recent.append(key)
        command = parse_vault_command(message.text)
        if command is not None:
            self.handle_vault_command(message, command)
            return
        self.api.typing(self.account, message.reply_to)
        text, notices = self.answer(message)
        self.send(message.reply_to, text)
        for notice in notices:
            # Plain text, exactly as built by the runtime: what you approve is
            # what gets sent.
            self.api.send(self.account, message.reply_to, notice, styled=False)

    def handle_vault_command(self, message: InboundMessage, command: Any) -> None:
        """/vault commands go straight to the vault: never to Andy or memory."""
        result: dict[str, Any] = {}
        if command.op != "help":
            if self.vault_admin is None:
                result = {"ok": False, "error": "VAULT_UNAVAILABLE"}
            else:
                result = self.vault_admin.call(command.op, message.user_id, **command.fields)
        logger.info("Vault command op=%s ok=%s error=%s", command.op, result.get("ok"), result.get("error"))
        # Plain text: a revealed value must not be mangled by text styles.
        timestamp = self.api.send(self.account, message.reply_to, format_vault_reply(command, result), styled=False)
        if command.op == "reveal" and result.get("ok") and timestamp:
            self._schedule_delete(message.reply_to, timestamp, time.time() + REVEAL_DELETE_SECONDS)

    # -- deleting revealed values ---------------------------------------------------
    def _schedule_delete(self, recipient: str, timestamp: int, due: float, save: bool = True) -> None:
        if save:
            with self._pending_lock:
                self._pending_deletes.append({"to": recipient, "ts": timestamp, "due": due})
                self._save_pending_deletes()
        timer = threading.Timer(max(0.0, due - time.time()), self._delete_quietly, args=(recipient, timestamp))
        timer.daemon = True
        timer.start()

    def _delete_quietly(self, recipient: str, timestamp: int) -> None:
        try:
            self.api.remote_delete(self.account, recipient, timestamp)
        except SignalApiError as exc:
            logger.warning("Could not delete a revealed value: %s", exc)
        with self._pending_lock:
            self._pending_deletes = [d for d in self._pending_deletes if d["ts"] != timestamp]
            self._save_pending_deletes()

    def _save_pending_deletes(self) -> None:
        if not self.pending_deletes_path:
            return
        try:
            tmp = self.pending_deletes_path + ".tmp"
            with open(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as f:
                json.dump(self._pending_deletes, f)
            os.replace(tmp, self.pending_deletes_path)
        except OSError as exc:
            logger.warning("Could not save pending deletes: %s", type(exc).__name__)

    def resume_pending_deletes(self) -> None:
        """After a restart: delete revealed values whose time has come (or wait for it)."""
        if not self.pending_deletes_path:
            return
        try:
            with open(self.pending_deletes_path) as f:
                pending = [d for d in json.load(f) if {"to", "ts", "due"} <= d.keys()]
        except FileNotFoundError:
            return
        except (OSError, ValueError, AttributeError, TypeError) as exc:
            logger.warning("Could not read pending deletes: %s", type(exc).__name__)
            return
        with self._pending_lock:
            self._pending_deletes = pending
        logger.info("Resuming %d pending delete(s) of revealed values", len(pending))
        for d in pending:
            self._schedule_delete(d["to"], d["ts"], d["due"], save=False)

    def answer(self, message: InboundMessage) -> tuple[str, list[str]]:
        images = []
        for attachment in usable_images(message.attachments):
            try:
                images.append(
                    {"data": self.api.attachment_base64(attachment.id), "media_type": attachment.content_type}
                )
            except SignalApiError as exc:
                logger.warning("Could not fetch an attachment: %s", exc)
        if not message.text.strip() and not images:
            return "I can only read text and images (JPEG, PNG, GIF, WebP) for now.", []
        session_id = session_id_for(message.user_id, local_now(self.timezone_name))
        # Sensitive values go to the vault before anything leaves the relay.
        text, redactions = redact_and_store(message.text, message.user_id, self.vault_store)
        payload = build_payload(message, session_id, images)
        payload["message"] = text
        if redactions:
            payload["redactions"] = [r.to_dict() for r in redactions]
        started = time.monotonic()
        try:
            response = self.agentcore.invoke_agent_runtime(
                agentRuntimeArn=self.runtime_arn,
                runtimeSessionId=session_id,
                payload=json.dumps(payload).encode(),
                contentType="application/json",
                accept="application/json",
            )
            body = json.loads(response["response"].read())
        except Exception as exc:  # noqa: BLE001
            logger.error("Agent invocation failed: %s", type(exc).__name__)
            body = {"ok": False}
        logger.info(
            "Answered user=%s ok=%s images=%d in %.1fs",
            message.user_id, bool(body.get("ok")), len(images), time.monotonic() - started,
        )
        return reply_text(body), reply_notices(body)

    def send(self, recipient: str, text: str) -> None:
        if not text:
            return
        # Placeholders are for Andy; on your phone they read better as a lock.
        text = re.sub(r"⟦vault:([a-z0-9_-]+)⟧", r"🔐\1", text)
        text = re.sub(r"⟦redacted:([a-z0-9_-]+)⟧", r"[hidden \1]", text)
        self.api.send(self.account, recipient, to_signal_styled(text))

    # -- outbound (reminders) -----------------------------------------------------
    def outbound_loop(self) -> None:
        while not self.stop.is_set():
            try:
                self.poll_outbound_once()
            except Exception as exc:  # noqa: BLE001
                logger.warning("Outbound poll failed (%s)", type(exc).__name__)
                self.stop.wait(10)

    def poll_outbound_once(self) -> None:
        response = self.sqs.receive_message(
            QueueUrl=self.queue_url, MaxNumberOfMessages=10, WaitTimeSeconds=20, VisibilityTimeout=60
        )
        for msg in response.get("Messages", []):
            try:
                body = json.loads(msg["Body"])
                user_id, text = str(body["user_id"]), str(body["text"]).strip()
            except (ValueError, KeyError, TypeError):
                logger.error("Malformed outbound message; leaving it for the dead-letter queue")
                continue
            recipient = self.allowlist.recipient_for(user_id)
            if not recipient:
                # Not deleted: after 5 tries it lands in the DLQ, which alarms.
                logger.error("No Signal address for user=%s; reminder not delivered", user_id)
                continue
            try:
                self.send(recipient, text)
            except SignalApiError as exc:
                logger.error("Reminder send failed (%s); will retry", exc)
                continue
            self.sqs.delete_message(QueueUrl=self.queue_url, ReceiptHandle=msg["ReceiptHandle"])
            logger.info("Delivered a %s to user=%s", body.get("kind", "message"), user_id)

    # -- health ---------------------------------------------------------------------
    def connected(self) -> bool:
        fresh = time.monotonic() - self.last_socket_activity < STALE_SOCKET_SECONDS
        return fresh and self.api.healthy()

    def heartbeat_loop(self) -> None:
        last_refresh = time.monotonic()
        while not self.stop.wait(HEARTBEAT_SECONDS):
            if time.monotonic() - last_refresh > ALLOWLIST_REFRESH_SECONDS:
                self.refresh_allowlist()
                last_refresh = time.monotonic()
            if not self.connected():
                logger.warning("Signal not connected; skipping heartbeat")
                continue
            try:
                self.cloudwatch.put_metric_data(
                    Namespace=HEARTBEAT_NAMESPACE,
                    MetricData=[{
                        "MetricName": "Heartbeat",
                        "Dimensions": [{"Name": "Stack", "Value": self.stack_name}],
                        "Value": 1,
                        "Unit": "Count",
                    }],
                )
            except Exception as exc:  # noqa: BLE001
                logger.warning("Heartbeat failed (%s)", type(exc).__name__)

    # -- lifecycle ------------------------------------------------------------------
    def run(self) -> None:
        self.account = self.wait_for_account()
        logger.info("Using Signal account %s", sender_key(self.account))
        self.refresh_allowlist()
        if self.profile_name:
            self.api.set_profile_name(self.account, self.profile_name)
        self.resume_pending_deletes()
        threads = [
            threading.Thread(target=loop, name=loop.__name__, daemon=True)
            for loop in (self.receiver_loop, self.worker_loop, self.outbound_loop, self.heartbeat_loop)
        ]
        for thread in threads:
            thread.start()
        while not self.stop.is_set():
            dead = [t.name for t in threads if not t.is_alive()]
            if dead:
                logger.error("Thread(s) died: %s; exiting so ECS restarts the task", ",".join(dead))
                sys.exit(1)
            self.stop.wait(5)


def ssm_allowlist_loader(ssm: Any, parameter_name: str) -> Callable[[], Allowlist]:
    def load() -> Allowlist:
        try:
            value = ssm.get_parameter(Name=parameter_name, WithDecryption=True)["Parameter"]["Value"]
        except Exception as exc:  # noqa: BLE001
            if type(exc).__name__ == "ParameterNotFound":
                return Allowlist()
            raise
        return Allowlist.parse(value)

    return load


def main() -> None:
    logging.basicConfig(level=os.environ.get("LOG_LEVEL", "INFO"), format="%(levelname)s %(name)s %(message)s")
    import boto3
    from botocore.config import Config

    region = os.environ.get("AWS_REGION", "us-west-2")
    relay = Relay(
        signal_api=SignalApi(os.environ.get("SIGNAL_API_URL", "http://127.0.0.1:8080")),
        # No automatic retries: a retried invocation could run Andy's tools twice.
        agentcore=boto3.client(
            "bedrock-agentcore", region_name=region,
            config=Config(read_timeout=150, retries={"max_attempts": 1, "mode": "standard"}),
        ),
        sqs=boto3.client("sqs", region_name=region),
        cloudwatch=boto3.client("cloudwatch", region_name=region),
        load_allowlist=ssm_allowlist_loader(boto3.client("ssm", region_name=region), os.environ["ALLOWLIST_PARAMETER"]),
        runtime_arn=os.environ["AGENTCORE_RUNTIME_ARN"],
        queue_url=os.environ["OUTBOUND_QUEUE_URL"],
        stack_name=os.environ.get("STACK_NAME", "gp-agent"),
        timezone_name=os.environ.get("USER_TIMEZONE", "America/Los_Angeles"),
        profile_name=os.environ.get("SIGNAL_PROFILE_NAME", "Andy"),
        pending_deletes_path=os.environ.get("PENDING_DELETES_FILE"),
    )
    lambda_client = boto3.client("lambda", region_name=region, config=Config(read_timeout=20))
    if os.environ.get("VAULT_STORE_FUNCTION"):
        relay.vault_store = VaultClient(lambda_client, os.environ["VAULT_STORE_FUNCTION"])
    if os.environ.get("VAULT_ADMIN_FUNCTION"):
        relay.vault_admin = VaultClient(lambda_client, os.environ["VAULT_ADMIN_FUNCTION"])
    signal.signal(signal.SIGTERM, lambda *_: relay.stop.set())
    relay.run()


if __name__ == "__main__":
    main()
