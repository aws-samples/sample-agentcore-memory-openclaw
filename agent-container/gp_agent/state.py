"""Short-lived agent state in DynamoDB (``STATE_TABLE``), expiring via TTL.

Keys (``pk``):
- ``connect#<code>``: a pending Google sign-in (user, AgentCore session URI,
  authorization URL); read by the connect Lambda, 10 minutes.
- ``pending#<user_id>#<approval id>``: an action waiting for the user's 👍 (an
  email to send or a calendar change), with its exact content; 1 hour.
- ``calcheck#<user_id>``, ``news#<user_id>``: what the morning calendar check
  and news digest already mentioned, and today's message; 60 days.
- ``newsday-<date>#<user_id>``: that day's news stories, for recaps; 400 days.
- ``links#<user_id>``: the last links Andy was shown, which he may open; 60 days.
- ``seen#<user_id>``: the days the user last wrote; 60 days.

Expiry is also checked on read (DynamoDB TTL deletes lazily).
"""

from __future__ import annotations

import json
import logging
import secrets
import time
from typing import Any, Optional

logger = logging.getLogger("gp_agent.state")

PENDING_TTL_SECONDS = 3600
DAILY_TTL_SECONDS = 60 * 86400


class StateStore:
    def __init__(self, table: Any, now=time.time) -> None:
        self._table = table  # boto3 DynamoDB Table resource
        self._now = now

    @classmethod
    def from_env(cls) -> Optional["StateStore"]:
        import os

        name = os.environ.get("STATE_TABLE")
        if not name:
            return None
        import boto3

        return cls(boto3.resource("dynamodb").Table(name))

    def put_connect(self, code: str, user_id: str, session_uri: str, auth_url: str, *, ttl: int) -> None:
        self._table.put_item(Item={
            "pk": f"connect#{code}", "user_id": user_id, "session_uri": session_uri,
            "auth_url": auth_url, "expires_at": int(self._now()) + ttl,
        })

    def put_pending(self, user_id: str, kind: str, data: dict[str, Any], *, ttl: int = PENDING_TTL_SECONDS) -> str:
        """Store an action and return the id that approves it."""
        approval_id = secrets.token_hex(12)
        self._table.put_item(Item={
            "pk": f"pending#{user_id}#{approval_id}", "kind": kind, "data": json.dumps(data),
            "expires_at": int(self._now()) + ttl,
        })
        return approval_id

    def get_daily(self, job: str, user_id: str) -> dict[str, Any]:
        """``{"mentioned": {key: ISO date}, "date", "text"}`` (errors propagate:
        without this record a daily job would repeat itself)."""
        item = self._table.get_item(Key={"pk": f"{job}#{user_id}"}, ConsistentRead=True).get("Item")
        if not item or int(item.get("expires_at", 0)) < self._now():
            return {"mentioned": {}, "date": "", "text": ""}
        return json.loads(item["data"])

    def put_daily(self, job: str, user_id: str, data: dict[str, Any], *, ttl: int = DAILY_TTL_SECONDS) -> None:
        self._table.put_item(Item={
            "pk": f"{job}#{user_id}", "data": json.dumps(data),
            "expires_at": int(self._now()) + ttl,
        })

    def take_pending(self, user_id: str, approval_id: str) -> Optional[dict[str, Any]]:
        """Delete and return the pending action, atomically (approve once)."""
        try:
            item = self._table.delete_item(
                Key={"pk": f"pending#{user_id}#{approval_id}"}, ReturnValues="ALL_OLD"
            ).get("Attributes")
        except Exception:  # noqa: BLE001
            logger.warning("Could not take the pending action", exc_info=True)
            return None
        if not item or int(item.get("expires_at", 0)) < self._now():
            return None
        return {"kind": item["kind"], "data": json.loads(item["data"])}
