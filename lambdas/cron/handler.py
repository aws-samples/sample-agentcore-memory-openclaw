"""Reminder (cron) Lambda: run a scheduled turn and queue the reply for Signal.

EventBridge Scheduler invokes this function with the payload the agent wrote
when it created the schedule (see ``gp_agent.scheduling``)::

    {"user_ids": ["owner"], "task_type": "call_mom"}

For each user it invokes the AgentCore Runtime with ``invocation_type="cron"``.
A non-empty reply is sent to the outbound SQS FIFO queue, which the Signal relay
drains and delivers. The Lambda never sees phone numbers or Signal identities:
the relay maps ``user_id`` to the recipient.

Outbound message body (JSON)::

    {"user_id": "owner", "text": "...", "kind": "reminder", "task_type": "call_mom"}

Environment variables (set by CloudFormation):

* ``AGENTCORE_RUNTIME_ARN``: the runtime to invoke.
* ``OUTBOUND_QUEUE_URL``: the outbound SQS FIFO queue.

Message text is never logged.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import uuid
from typing import Any, Optional

import boto3
from botocore.config import Config

logger = logging.getLogger()
logger.setLevel(os.environ.get("LOG_LEVEL", "INFO"))

RUNTIME_ARN_ENV = "AGENTCORE_RUNTIME_ARN"
OUTBOUND_QUEUE_URL_ENV = "OUTBOUND_QUEUE_URL"

DEFAULT_TASK_TYPE = "scheduled_check"
REMINDER_KIND = "reminder"
# AgentCore requires a runtimeSessionId of at least 33 characters.
_MIN_SESSION_ID_LENGTH = 33
_RUNTIME_READ_TIMEOUT_SECONDS = 45
_RUNTIME_CONNECT_TIMEOUT_SECONDS = 10
# Stop starting new runtime calls when less than this much budget remains.
_TIME_BUDGET_FLOOR_MS = 8000

_agentcore_client = None
_sqs_client = None


def _get_agentcore_client():
    """Process-cached AgentCore data-plane client with bounded timeouts."""
    global _agentcore_client
    if _agentcore_client is None:
        _agentcore_client = boto3.client(
            "bedrock-agentcore",
            config=Config(
                read_timeout=_RUNTIME_READ_TIMEOUT_SECONDS,
                connect_timeout=_RUNTIME_CONNECT_TIMEOUT_SECONDS,
                retries={"max_attempts": 1},
            ),
        )
    return _agentcore_client


def _get_sqs_client():
    """Process-cached SQS client."""
    global _sqs_client
    if _sqs_client is None:
        _sqs_client = boto3.client("sqs")
    return _sqs_client


def _new_session_id(user_id: str) -> str:
    """Runtime session id of at least 33 characters."""
    session_id = f"cron-{user_id}-{uuid.uuid4().hex}"
    if len(session_id) < _MIN_SESSION_ID_LENGTH:
        session_id = (session_id + uuid.uuid4().hex)[:_MIN_SESSION_ID_LENGTH]
    return session_id


def _parse_event(event: Any) -> tuple[str, list[str]]:
    """Return ``(task_type, user_ids)``; malformed entries are skipped."""
    if not isinstance(event, dict):
        return DEFAULT_TASK_TYPE, []
    task_type = str(event.get("task_type") or DEFAULT_TASK_TYPE)
    raw_ids = event.get("user_ids", [])
    if not isinstance(raw_ids, list):
        logger.warning("user_ids is not a list; ignoring (task_type=%s)", task_type)
        return task_type, []
    user_ids = [str(raw).strip() for raw in raw_ids if raw is not None and str(raw).strip()]
    return task_type, user_ids


def _read_runtime_body(response: dict) -> bytes:
    """Normalize the ``invoke_agent_runtime`` response body to bytes."""
    body = response.get("response")
    if body is None:
        return b""
    if isinstance(body, bytes):
        return body
    if isinstance(body, str):
        return body.encode("utf-8")
    if hasattr(body, "read"):
        return body.read()
    try:
        return b"".join(c if isinstance(c, bytes) else str(c).encode("utf-8") for c in body)
    except TypeError:
        return b""


def _extract_response_text(raw_body: bytes | str) -> Optional[str]:
    """The envelope's text on success (``""`` = nothing to send), else ``None``."""
    if isinstance(raw_body, bytes):
        raw_body = raw_body.decode("utf-8", errors="replace")
    raw_body = raw_body.strip()
    if not raw_body:
        return None
    try:
        envelope = json.loads(raw_body)
    except ValueError:
        logger.warning("Runtime response was not valid JSON; skipping delivery")
        return None
    if not isinstance(envelope, dict) or not envelope.get("ok"):
        logger.warning("Runtime returned a non-success envelope; skipping delivery")
        return None
    text = envelope.get("text")
    return text.strip() if isinstance(text, str) else ""


def _invoke_runtime(runtime_arn: str, user_id: str, task_type: str) -> Optional[str]:
    """Run one cron turn; failures are logged and isolated per user."""
    session_id = _new_session_id(user_id)
    payload = {
        "user_id": user_id,
        "session_id": session_id,
        "channel": "cron",
        "invocation_type": "cron",
        "task_type": task_type,
        "message": task_type,
    }
    try:
        response = _get_agentcore_client().invoke_agent_runtime(
            agentRuntimeArn=runtime_arn,
            runtimeSessionId=session_id,
            payload=json.dumps(payload).encode("utf-8"),
            contentType="application/json",
            accept="application/json",
        )
    except Exception as exc:  # noqa: BLE001
        logger.error("AgentCore invocation failed (task=%s): %s", task_type, type(exc).__name__)
        return None
    return _extract_response_text(_read_runtime_body(response))


def _enqueue(queue_url: str, user_id: str, task_type: str, text: str, request_id: str) -> bool:
    """Send one reminder to the outbound FIFO queue (one group per user)."""
    dedup = hashlib.sha256(f"{request_id}:{user_id}:{task_type}".encode()).hexdigest()
    try:
        _get_sqs_client().send_message(
            QueueUrl=queue_url,
            MessageBody=json.dumps(
                {"user_id": user_id, "text": text, "kind": REMINDER_KIND, "task_type": task_type}
            ),
            MessageGroupId=user_id,
            MessageDeduplicationId=dedup,
        )
        return True
    except Exception as exc:  # noqa: BLE001
        logger.error("Queueing reminder failed (task=%s): %s", task_type, type(exc).__name__)
        return False


def _remaining_millis(context: Any) -> float:
    getter = getattr(context, "get_remaining_time_in_millis", None)
    if callable(getter):
        try:
            return float(getter())
        except Exception:  # noqa: BLE001
            return float("inf")
    return float("inf")


def lambda_handler(event: dict, context: Any) -> dict:
    """Entry point for EventBridge Scheduler.

    Returns:
        ``{"task_type", "processed", "queued", "failed", "skipped"}``.
    """
    runtime_arn = os.environ.get(RUNTIME_ARN_ENV, "")
    queue_url = os.environ.get(OUTBOUND_QUEUE_URL_ENV, "")
    task_type, user_ids = _parse_event(event)
    summary = {"task_type": task_type, "processed": 0, "queued": 0, "failed": 0, "skipped": 0}

    if not runtime_arn or not queue_url:
        logger.error("Missing required configuration")
        return summary
    if not user_ids:
        logger.info("No user_ids in payload (task=%s); nothing to do", task_type)
        return summary

    request_id = getattr(context, "aws_request_id", "") or uuid.uuid4().hex
    for user_id in user_ids:
        if _remaining_millis(context) < _TIME_BUDGET_FLOOR_MS:
            logger.warning("Stopping early to stay within the timeout (task=%s)", task_type)
            break
        summary["processed"] += 1
        text = _invoke_runtime(runtime_arn, user_id, task_type)
        if text is None:
            summary["failed"] += 1
        elif not text:
            summary["skipped"] += 1  # a sweep with nothing due
        elif _enqueue(queue_url, user_id, task_type, text, request_id):
            summary["queued"] += 1
        else:
            summary["failed"] += 1

    logger.info("Cron cycle complete: %s", json.dumps(summary))
    if summary["failed"]:
        # Raising counts as a Lambda error (the cron-errors alarm emails you) and
        # makes EventBridge Scheduler retry, instead of the reminder vanishing.
        raise RuntimeError(f"{summary['failed']} reminder(s) not delivered")
    return summary
