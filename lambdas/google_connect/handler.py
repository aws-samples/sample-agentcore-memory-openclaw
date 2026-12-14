"""Google sign-in endpoint (Lambda function URL), for AgentCore Identity.

Andy sends the user a link to ``/start?n=<code>``. The code is a random,
one-time value the runtime stored with the AgentCore authorization URL and
session URI (``connect#<code>`` in the state table, 10 minutes).

1. ``/start``: set an HttpOnly cookie holding the code, then redirect to
   Google (through AgentCore's authorization URL).
2. Google → AgentCore → ``/callback?session_id=...``: only a browser carrying
   the cookie for *that* session may finish. We then call
   ``CompleteResourceTokenAuth`` for the user who asked (session binding), and
   the code is spent.

Nothing here sees a Google token: AgentCore keeps them.
"""

from __future__ import annotations

import html
import logging
import os
import re
import time
from typing import Any

import boto3
from botocore.exceptions import ClientError

logger = logging.getLogger()
logger.setLevel(logging.INFO)

COOKIE = "gp_connect"
_CODE_RE = re.compile(r"^[A-Za-z0-9_-]{20,64}$")

_table = None
_identity = None


def _clients():
    global _table, _identity
    if _table is None:
        _table = boto3.resource("dynamodb").Table(os.environ["STATE_TABLE"])
        _identity = boto3.client("bedrock-agentcore")
    return _table, _identity


def _page(status: int, title: str, text: str, **extra: Any) -> dict[str, Any]:
    body = (
        "<!doctype html><meta charset=utf-8><meta name=viewport content='width=device-width'>"
        f"<title>{html.escape(title)}</title>"
        "<body style='font:17px system-ui;margin:12vh auto;max-width:28em;padding:0 1em;text-align:center'>"
        f"<h2>{html.escape(title)}</h2><p>{html.escape(text)}</p>"
    )
    return {"statusCode": status, "headers": {**_SECURITY_HEADERS, "Content-Type": "text/html; charset=utf-8"},
            "body": body, **extra}


_SECURITY_HEADERS = {
    "Cache-Control": "no-store",
    "Referrer-Policy": "no-referrer",
    "X-Content-Type-Options": "nosniff",
    "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'",
    "X-Frame-Options": "DENY",
}

EXPIRED = ("Link expired", "This sign-in link has expired or was already used. Ask Andy again for a new one.")


def _cookie(event: dict[str, Any]) -> str:
    for raw in event.get("cookies") or []:
        name, _, value = raw.strip().partition("=")
        if name == COOKIE:
            return value
    return ""


def _load(table, code: str):
    if not _CODE_RE.match(code or ""):
        return None
    item = table.get_item(Key={"pk": f"connect#{code}"}, ConsistentRead=True).get("Item")
    if not item or int(item.get("expires_at", 0)) < time.time() or item.get("used"):
        return None
    return item


def handle(event: dict[str, Any], table, identity) -> dict[str, Any]:
    if (event.get("requestContext") or {}).get("http", {}).get("method", "GET") != "GET":
        return _page(405, "Not allowed", "")
    path = event.get("rawPath", "")
    params = event.get("queryStringParameters") or {}

    if path == "/start":
        code = params.get("n", "")
        item = _load(table, code)
        if item is None:
            return _page(410, *EXPIRED)
        # Google's side of the link works once; a second tap would only show
        # its unhelpful "invalid request".
        try:
            table.update_item(
                Key={"pk": item["pk"]}, UpdateExpression="SET started = :t",
                ConditionExpression="attribute_exists(pk) AND attribute_not_exists(started)",
                ExpressionAttributeValues={":t": True},
            )
        except ClientError as exc:
            if exc.response.get("Error", {}).get("Code") == "ConditionalCheckFailedException":
                return _page(410, "Link already opened",
                             "Each sign-in link works once. Ask Andy again for a new one, and open "
                             "it in Safari or Chrome (not a private tab).")
            raise
        logger.info("Google sign-in started")
        return {
            "statusCode": 302,
            "headers": {**_SECURITY_HEADERS, "Location": item["auth_url"]},
            "cookies": [f"{COOKIE}={code}; Max-Age=600; Path=/; Secure; HttpOnly; SameSite=Lax"],
            "body": "",
        }

    if path == "/callback":
        session_id = params.get("session_id", "")
        item = _load(table, _cookie(event))
        if item is None:
            return _page(410, *EXPIRED)
        if not session_id or session_id != item["session_uri"]:
            logger.warning("Google sign-in callback for a different session; refused")
            return _page(400, "Couldn't finish", "This sign-in doesn't match the link you opened. Ask Andy for a new link.")
        try:  # spend the code first, so it can't be replayed
            table.update_item(
                Key={"pk": item["pk"]}, UpdateExpression="SET used = :t",
                ConditionExpression="attribute_exists(pk) AND attribute_not_exists(used)",
                ExpressionAttributeValues={":t": True},
            )
        except ClientError as exc:
            if exc.response.get("Error", {}).get("Code") == "ConditionalCheckFailedException":
                return _page(410, *EXPIRED)
            raise
        try:
            identity.complete_resource_token_auth(
                userIdentifier={"userId": item["user_id"]}, sessionUri=session_id
            )
        except ClientError as exc:
            err = exc.response.get("Error", {})
            logger.error("CompleteResourceTokenAuth failed: %s %s", err.get("Code"), str(err.get("Message", ""))[:500])
            return _page(502, "Couldn't finish", "Google sign-in didn't complete. Ask Andy for a new link.")
        logger.info("Google sign-in completed")
        return _page(200, "Google connected ✅", "You can close this page and go back to Signal.",
                     cookies=[f"{COOKIE}=; Max-Age=0; Path=/; Secure; HttpOnly; SameSite=Lax"])

    return _page(404, "Not found", "")


def lambda_handler(event, context):  # noqa: ARG001
    table, identity = _clients()
    return handle(event, table, identity)
