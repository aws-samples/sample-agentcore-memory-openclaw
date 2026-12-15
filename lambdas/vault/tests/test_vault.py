import pytest

import handler
from handler import Vault, handle

STORE_OPS = {"store", "list"}
ADMIN_OPS = {"add", "list", "reveal", "delete", "set_pin"}


class FakeTable:
    def __init__(self):
        self.items = {}

    def put_item(self, Item, ConditionExpression=None, ExpressionAttributeNames=None):
        key = (Item["user_id"], Item["item"])
        if ConditionExpression and key in self.items:
            from botocore.exceptions import ClientError
            raise ClientError({"Error": {"Code": "ConditionalCheckFailedException"}}, "PutItem")
        self.items[key] = dict(Item)

    def get_item(self, Key):
        item = self.items.get((Key["user_id"], Key["item"]))
        return {"Item": dict(item)} if item else {}

    def delete_item(self, Key):
        self.items.pop((Key["user_id"], Key["item"]), None)

    def update_item(self, Key, UpdateExpression, ExpressionAttributeValues):
        item = self.items[(Key["user_id"], Key["item"])]
        for part in UpdateExpression.replace("SET ", "").split(","):
            name, placeholder = (p.strip() for p in part.split("="))
            item[name] = ExpressionAttributeValues[placeholder]

    def query(self, KeyConditionExpression):
        user_id = KeyConditionExpression.get_expression()["values"][0].get_expression()["values"][1]
        return {"Items": [dict(v) for (u, k), v in self.items.items() if u == user_id and k.startswith("secret#")]}


class FakeKms:
    """Encrypts reversibly; decrypt fails if the encryption context differs."""

    def encrypt(self, KeyId, Plaintext, EncryptionContext):
        return {"CiphertextBlob": repr(sorted(EncryptionContext.items())).encode() + b"|" + Plaintext[::-1]}

    def decrypt(self, CiphertextBlob, KeyId, EncryptionContext):
        context, _, body = CiphertextBlob.partition(b"|")
        if context != repr(sorted(EncryptionContext.items())).encode():
            raise PermissionError("InvalidCiphertextException")
        return {"Plaintext": body[::-1]}


@pytest.fixture
def vault(monkeypatch):
    monkeypatch.setattr(handler, "PIN_ITERATIONS", 1000)
    clock = {"t": 1_000_000.0}
    v = Vault(FakeTable(), FakeKms(), "key", now=lambda: clock["t"])
    v.clock = clock
    return v


def test_store_dedupes_and_labels(vault):
    out = handle({"op": "store", "user_id": "owner", "items": [
        {"kind": "ssn", "value": "123-45-6789"},
        {"kind": "card", "value": "4111 1111 1111 1111"},
        {"kind": "ssn", "value": "123-45-6789"},
        {"kind": "ssn", "value": "987-65-4321"},
    ]}, vault, STORE_OPS)
    assert out == {"ok": True, "labels": ["ssn", "card-1111", "ssn", "ssn-2"]}
    again = handle({"op": "store", "user_id": "owner", "items": [{"kind": "ssn", "value": "987-65-4321"}]}, vault, STORE_OPS)
    assert again["labels"] == ["ssn-2"]
    listed = handle({"op": "list", "user_id": "owner"}, vault, STORE_OPS)
    assert listed["items"] == [
        {"label": "card-1111", "kind": "card", "masked": "••••1111"},
        {"label": "ssn", "kind": "ssn", "masked": "••••"},
        {"label": "ssn-2", "kind": "ssn", "masked": "••••"},
    ]
    assert listed["has_pin"] is False
    # Stored ciphertext never contains the value in the clear.
    assert all(b"123-45-6789" not in i.get("ciphertext", b"") for i in vault.table.items.values())


def test_store_function_cannot_reveal(vault):
    for op in ("reveal", "delete", "set_pin", "add"):
        assert handle({"op": op, "user_id": "owner"}, vault, STORE_OPS) == {"ok": False, "error": "OP_NOT_ALLOWED"}


def test_reveal_requires_pin_and_locks_out(vault):
    handle({"op": "store", "user_id": "owner", "items": [{"kind": "ssn", "value": "123-45-6789"}]}, vault, STORE_OPS)
    assert handle({"op": "reveal", "user_id": "owner", "label": "ssn", "pin": "123456"}, vault, ADMIN_OPS)["error"] == "NO_PIN"
    assert handle({"op": "set_pin", "user_id": "owner", "new_pin": "1234"}, vault, ADMIN_OPS)["error"] == "WEAK_PIN"
    assert handle({"op": "set_pin", "user_id": "owner", "new_pin": "482913"}, vault, ADMIN_OPS) == {"ok": True}
    assert handle({"op": "set_pin", "user_id": "owner", "new_pin": "111111"}, vault, ADMIN_OPS)["error"] == "NEED_OLD_PIN"
    ok = handle({"op": "reveal", "user_id": "owner", "label": "ssn", "pin": "482913"}, vault, ADMIN_OPS)
    assert ok == {"ok": True, "value": "123-45-6789"}
    assert handle({"op": "reveal", "user_id": "owner", "label": "nope", "pin": "482913"}, vault, ADMIN_OPS)["error"] == "NOT_FOUND"
    for _ in range(4):
        assert handle({"op": "reveal", "user_id": "owner", "label": "ssn", "pin": "000000"}, vault, ADMIN_OPS)["error"] == "BAD_PIN"
    assert handle({"op": "reveal", "user_id": "owner", "label": "ssn", "pin": "000000"}, vault, ADMIN_OPS)["error"] == "LOCKED"
    # Even the right PIN is refused while locked...
    assert handle({"op": "reveal", "user_id": "owner", "label": "ssn", "pin": "482913"}, vault, ADMIN_OPS)["error"] == "LOCKED"
    # ...and works again after an hour.
    vault.clock["t"] += 3601
    assert handle({"op": "reveal", "user_id": "owner", "label": "ssn", "pin": "482913"}, vault, ADMIN_OPS)["ok"]


def test_users_are_isolated(vault):
    handle({"op": "store", "user_id": "owner", "items": [{"kind": "ssn", "value": "123-45-6789"}]}, vault, STORE_OPS)
    handle({"op": "set_pin", "user_id": "other", "new_pin": "222222"}, vault, ADMIN_OPS)
    assert handle({"op": "reveal", "user_id": "other", "label": "ssn", "pin": "222222"}, vault, ADMIN_OPS)["error"] == "NOT_FOUND"
    assert handle({"op": "list", "user_id": "other"}, vault, ADMIN_OPS)["items"] == []
    # A ciphertext copied to another user's row won't decrypt (context mismatch).
    row = dict(vault.table.items[("owner", "secret#ssn")], user_id="other")
    vault.table.items[("other", "secret#ssn")] = row
    with pytest.raises(PermissionError):
        vault.reveal("other", "ssn", "222222")


def test_add_and_delete(vault):
    handle({"op": "set_pin", "user_id": "owner", "new_pin": "482913"}, vault, ADMIN_OPS)
    assert handle({"op": "add", "user_id": "owner", "label": "wifi", "value": "hunter2!"}, vault, ADMIN_OPS) == {"ok": True, "label": "wifi"}
    assert handle({"op": "add", "user_id": "owner", "label": "Bad Label", "value": "x"}, vault, ADMIN_OPS)["error"] == "INVALID_INPUT"
    assert handle({"op": "delete", "user_id": "owner", "label": "wifi", "pin": "000000"}, vault, ADMIN_OPS)["error"] == "BAD_PIN"
    assert handle({"op": "delete", "user_id": "owner", "label": "wifi", "pin": "482913"}, vault, ADMIN_OPS) == {"ok": True}
    assert handle({"op": "list", "user_id": "owner"}, vault, ADMIN_OPS)["items"] == []


@pytest.mark.parametrize("event", [{"op": "store", "user_id": "../x", "items": []}, {"op": "store", "user_id": "owner", "items": []},
                                   {"op": "store", "user_id": "owner", "items": [{"kind": "BAD KIND", "value": "x"}]}])
def test_rejects_bad_input(vault, event):
    assert handle(event, vault, STORE_OPS)["ok"] is False


def test_add_never_overwrites_a_stored_secret(vault):
    handle({"op": "store", "user_id": "owner", "items": [{"kind": "ssn", "value": "123-45-6789"}]}, vault, STORE_OPS)
    out = handle({"op": "add", "user_id": "owner", "label": "ssn", "value": "000"}, vault, ADMIN_OPS)
    assert out == {"ok": False, "error": "LABEL_TAKEN"}
    handle({"op": "set_pin", "user_id": "owner", "new_pin": "246810"}, vault, ADMIN_OPS)
    assert handle({"op": "reveal", "user_id": "owner", "label": "ssn", "pin": "246810"}, vault, ADMIN_OPS)["value"] == "123-45-6789"
