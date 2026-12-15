"""The vault: encrypted storage for sensitive values (SSN, cards, passwords...).

Deployed twice from this file, with different ``ALLOWED_OPS``:

- ``<stack>-vault-store`` (``store,list``): called by the agent runtime and the
  relay. Stores values and lists labels; it never returns a value.
- ``<stack>-vault-admin`` (``add,list,reveal,delete,set_pin``): called ONLY by
  the Signal relay, for ``/vault`` commands. Reveal and delete need the PIN.

So the model-driven runtime can put secrets in but can never get them out.

Values are encrypted with a dedicated KMS key (encryption context: user id and
label) before they reach DynamoDB. The PIN is stored as a salted PBKDF2 hash;
5 wrong PINs lock the vault for an hour.

Logs carry the operation and outcome only. Two markers feed CloudWatch metric
filters (alarms email you): ``VAULT_REVEAL`` and ``VAULT_PIN_FAILURE``.
"""

from __future__ import annotations

import hashlib
import hmac
import logging
import os
import re
import secrets
import time
from typing import Any, Optional

import boto3
from botocore.exceptions import ClientError

logger = logging.getLogger()
logger.setLevel(logging.INFO)

USER_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
LABEL_RE = re.compile(r"^[a-z0-9_-]{1,40}$")
PIN_RE = re.compile(r"^\d{6,12}$")
LAST4_KINDS = frozenset({"card", "bank_account", "iban"})
MAX_VALUE_CHARS = 4096
PIN_ITERATIONS = 310_000
MAX_PIN_FAILURES = 5
LOCKOUT_SECONDS = 3600

_dynamodb = None
_kms = None


def _table():
    global _dynamodb
    if _dynamodb is None:
        _dynamodb = boto3.resource("dynamodb")
    return _dynamodb.Table(os.environ["VAULT_TABLE"])


def _kms_client():
    global _kms
    if _kms is None:
        _kms = boto3.client("kms")
    return _kms


# -- pure helpers ------------------------------------------------------------------
def mask(kind: str, last4: str) -> str:
    return f"••••{last4}" if kind in LAST4_KINDS and last4 else "••••"


def last4_of(kind: str, value: str) -> str:
    return re.sub(r"[\s-]", "", value)[-4:] if kind in LAST4_KINDS else ""


def base_label(kind: str, value: str) -> str:
    tail = last4_of(kind, value)
    return f"{kind}-{tail.lower()}" if tail else kind


def next_label(base: str, taken: set[str]) -> str:
    if base not in taken:
        return base
    n = 2
    while f"{base}-{n}" in taken:
        n += 1
    return f"{base}-{n}"


def hash_pin(pin: str, salt: bytes, iterations: int) -> bytes:
    return hashlib.pbkdf2_hmac("sha256", pin.encode(), salt, iterations)


class LabelTaken(Exception):
    pass


# -- storage ------------------------------------------------------------------------
class Vault:
    def __init__(self, table: Any, kms: Any, key_id: str, now=time.time) -> None:
        self.table = table
        self.kms = kms
        self.key_id = key_id
        self.now = now

    def _items(self, user_id: str) -> list[dict[str, Any]]:
        from boto3.dynamodb.conditions import Key

        response = self.table.query(
            KeyConditionExpression=Key("user_id").eq(user_id) & Key("item").begins_with("secret#")
        )
        return response.get("Items", [])

    def _encrypt(self, user_id: str, label: str, value: str) -> bytes:
        return self.kms.encrypt(
            KeyId=self.key_id,
            Plaintext=value.encode(),
            EncryptionContext={"user_id": user_id, "label": label},
        )["CiphertextBlob"]

    def _decrypt(self, user_id: str, item: dict[str, Any]) -> str:
        blob = item["ciphertext"]
        blob = bytes(blob.value if hasattr(blob, "value") else blob)
        return self.kms.decrypt(
            CiphertextBlob=blob,
            KeyId=self.key_id,
            EncryptionContext={"user_id": user_id, "label": item["label"]},
        )["Plaintext"].decode()

    def _put(self, user_id: str, label: str, kind: str, value: str, *, overwrite: bool = True) -> None:
        extra = {} if overwrite else {"ConditionExpression": "attribute_not_exists(#i)",
                                      "ExpressionAttributeNames": {"#i": "item"}}
        self.table.put_item(**extra, Item={
            "user_id": user_id,
            "item": f"secret#{label}",
            "label": label,
            "kind": kind,
            "last4": last4_of(kind, value),
            "ciphertext": self._encrypt(user_id, label, value),
            "created_at": int(self.now()),
        })

    # store: dedupe by value within a kind, otherwise create the next label.
    def store(self, user_id: str, items: list[dict[str, str]]) -> list[str]:
        existing = self._items(user_id)
        taken = {i["label"] for i in existing}
        known: dict[tuple[str, str], str] = {}  # (kind, value) -> label, decrypted lazily
        decrypted_kinds: set[str] = set()
        labels = []
        for entry in items:
            kind, value = str(entry["kind"]), str(entry["value"])[:MAX_VALUE_CHARS]
            if not LABEL_RE.match(kind) or not value:
                raise ValueError("invalid item")
            if kind not in decrypted_kinds:
                for item in existing:
                    if item["kind"] == kind:
                        known[(kind, self._decrypt(user_id, item))] = item["label"]
                decrypted_kinds.add(kind)
            label = known.get((kind, value))
            if label is None:
                label = next_label(base_label(kind, value), taken)
                self._put(user_id, label, kind, value)
                taken.add(label)
                known[(kind, value)] = label
            labels.append(label)
        return labels

    def add(self, user_id: str, label: str, value: str) -> str:
        if not LABEL_RE.match(label) or not value:
            raise ValueError("invalid label or value")
        # Never replace an existing secret: that would be a delete without the PIN.
        try:
            self._put(user_id, label, "note", value[:MAX_VALUE_CHARS], overwrite=False)
        except ClientError as exc:
            if exc.response.get("Error", {}).get("Code") == "ConditionalCheckFailedException":
                raise LabelTaken() from None
            raise
        return label

    def list(self, user_id: str) -> list[dict[str, str]]:
        return [
            {"label": i["label"], "kind": i["kind"], "masked": mask(i["kind"], i.get("last4", ""))}
            for i in sorted(self._items(user_id), key=lambda i: i["label"])
        ]

    # -- PIN ----------------------------------------------------------------------
    def _pin_item(self, user_id: str) -> Optional[dict[str, Any]]:
        return self.table.get_item(Key={"user_id": user_id, "item": "pin"}).get("Item")

    def has_pin(self, user_id: str) -> bool:
        return self._pin_item(user_id) is not None

    def check_pin(self, user_id: str, pin: str) -> Optional[str]:
        """``None`` when the PIN is right, else an error code."""
        item = self._pin_item(user_id)
        if item is None:
            return "NO_PIN"
        if int(item.get("locked_until", 0)) > self.now():
            return "LOCKED"
        salt = bytes(item["salt"].value if hasattr(item["salt"], "value") else item["salt"])
        expected = bytes(item["hash"].value if hasattr(item["hash"], "value") else item["hash"])
        if hmac.compare_digest(hash_pin(pin, salt, int(item.get("iterations", PIN_ITERATIONS))), expected):
            if int(item.get("failures", 0)):
                self.table.update_item(
                    Key={"user_id": user_id, "item": "pin"},
                    UpdateExpression="SET failures = :z, locked_until = :z",
                    ExpressionAttributeValues={":z": 0},
                )
            return None
        failures = int(item.get("failures", 0)) + 1
        locked_until = int(self.now()) + LOCKOUT_SECONDS if failures >= MAX_PIN_FAILURES else 0
        self.table.update_item(
            Key={"user_id": user_id, "item": "pin"},
            UpdateExpression="SET failures = :f, locked_until = :l",
            ExpressionAttributeValues={":f": 0 if locked_until else failures, ":l": locked_until},
        )
        logger.warning("VAULT_PIN_FAILURE locked=%s", bool(locked_until))
        return "LOCKED" if locked_until else "BAD_PIN"

    def set_pin(self, user_id: str, new_pin: str, old_pin: Optional[str]) -> Optional[str]:
        if not PIN_RE.match(new_pin or ""):
            return "WEAK_PIN"
        if self.has_pin(user_id):
            if not old_pin:
                return "NEED_OLD_PIN"
            error = self.check_pin(user_id, old_pin)
            if error:
                return error
        salt = secrets.token_bytes(16)
        iterations = PIN_ITERATIONS
        self.table.put_item(Item={
            "user_id": user_id, "item": "pin", "salt": salt, "hash": hash_pin(new_pin, salt, iterations),
            "iterations": iterations, "failures": 0, "locked_until": 0,
        })
        return None

    def _find(self, user_id: str, label: str) -> Optional[dict[str, Any]]:
        return self.table.get_item(Key={"user_id": user_id, "item": f"secret#{label}"}).get("Item")

    def reveal(self, user_id: str, label: str, pin: str) -> tuple[Optional[str], Optional[str]]:
        error = self.check_pin(user_id, pin)
        if error:
            return None, error
        item = self._find(user_id, label)
        if item is None:
            return None, "NOT_FOUND"
        logger.info("VAULT_REVEAL kind=%s", item["kind"])
        return self._decrypt(user_id, item), None

    def delete(self, user_id: str, label: str, pin: str) -> Optional[str]:
        error = self.check_pin(user_id, pin)
        if error:
            return error
        if self._find(user_id, label) is None:
            return "NOT_FOUND"
        self.table.delete_item(Key={"user_id": user_id, "item": f"secret#{label}"})
        return None


# -- entry point -------------------------------------------------------------------------
def handle(event: dict[str, Any], vault: Vault, allowed_ops: set[str]) -> dict[str, Any]:
    op = str(event.get("op", ""))
    user_id = str(event.get("user_id", ""))
    if op not in allowed_ops:
        logger.warning("Rejected op %r", op[:20])
        return {"ok": False, "error": "OP_NOT_ALLOWED"}
    if not USER_ID_RE.match(user_id):
        return {"ok": False, "error": "INVALID_USER"}
    try:
        if op == "store":
            items = event.get("items")
            if not isinstance(items, list) or not 0 < len(items) <= 20:
                return {"ok": False, "error": "INVALID_ITEMS"}
            return {"ok": True, "labels": vault.store(user_id, items)}
        if op == "list":
            return {"ok": True, "items": vault.list(user_id), "has_pin": vault.has_pin(user_id)}
        if op == "add":
            return {"ok": True, "label": vault.add(user_id, str(event.get("label", "")), str(event.get("value", "")))}
        if op == "set_pin":
            error = vault.set_pin(user_id, str(event.get("new_pin", "")), event.get("old_pin"))
            return {"ok": error is None, **({"error": error} if error else {})}
        if op == "reveal":
            value, error = vault.reveal(user_id, str(event.get("label", "")), str(event.get("pin", "")))
            return {"ok": True, "value": value} if error is None else {"ok": False, "error": error}
        if op == "delete":
            error = vault.delete(user_id, str(event.get("label", "")), str(event.get("pin", "")))
            return {"ok": error is None, **({"error": error} if error else {})}
    except LabelTaken:
        return {"ok": False, "error": "LABEL_TAKEN"}
    except ValueError:
        return {"ok": False, "error": "INVALID_INPUT"}
    return {"ok": False, "error": "UNKNOWN_OP"}


def lambda_handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
    allowed = {op.strip() for op in os.environ.get("ALLOWED_OPS", "").split(",") if op.strip()}
    vault = Vault(_table(), _kms_client(), os.environ["VAULT_KEY_ID"])
    result = handle(event if isinstance(event, dict) else {}, vault, allowed)
    logger.info("op=%s ok=%s error=%s", str(event.get("op", ""))[:20], result.get("ok"), result.get("error"))
    return result
