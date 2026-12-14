"""Short-lived agent state in DynamoDB (``STATE_TABLE``), expiring via TTL.

Keys (``pk``):
- ``connect#<code>``: a pending Google sign-in (user, AgentCore session URI,
  authorization URL); read by the connect Lambda, 10 minutes.
- ``pending#<user_id>``: the one action waiting for the user's ✅ (an email
  to send), with its exact content; 1 hour.

Expiry is also checked on read (DynamoDB TTL deletes lazily).
"""

from __future__ import annotations

import json
import logging
import time
from typing import Any, Optional

logger = logging.getLogger("gp_agent.state")

PENDING_TTL_SECONDS = 3600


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

    def put_pending(self, user_id: str, kind: str, data: dict[str, Any], *, ttl: int = PENDING_TTL_SECONDS) -> None:
        """Replace the user's pending action (only the latest can be approved)."""
        self._table.put_item(Item={
            "pk": f"pending#{user_id}", "kind": kind, "data": json.dumps(data),
            "expires_at": int(self._now()) + ttl,
        })

    def get_pending(self, user_id: str) -> Optional[dict[str, Any]]:
        try:
            item = self._table.get_item(Key={"pk": f"pending#{user_id}"}, ConsistentRead=True).get("Item")
        except Exception:  # noqa: BLE001
            logger.warning("Could not read the pending action", exc_info=True)
            return None
        if not item or int(item.get("expires_at", 0)) < self._now():
            return None
        return {"kind": item["kind"], "data": json.loads(item["data"])}

    def take_pending(self, user_id: str) -> Optional[dict[str, Any]]:
        """Delete and return the pending action, atomically (approve once)."""
        try:
            item = self._table.delete_item(
                Key={"pk": f"pending#{user_id}"}, ReturnValues="ALL_OLD"
            ).get("Attributes")
        except Exception:  # noqa: BLE001
            logger.warning("Could not take the pending action", exc_info=True)
            return None
        if not item or int(item.get("expires_at", 0)) < self._now():
            return None
        return {"kind": item["kind"], "data": json.loads(item["data"])}
