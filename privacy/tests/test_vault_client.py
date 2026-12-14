import io
import json

from gp_privacy.vault import VaultClient, privacy_note, redact_and_store


class FakeLambda:
    def __init__(self, result=None, fail=False):
        self.result = result
        self.fail = fail
        self.calls = []

    def invoke(self, FunctionName, Payload):
        self.calls.append(json.loads(Payload))
        if self.fail:
            raise RuntimeError("down")
        return {"Payload": io.BytesIO(json.dumps(self.result).encode())}


def test_stores_and_replaces():
    client = FakeLambda({"ok": True, "labels": ["ssn", "card-1111"]})
    text, red = redact_and_store("ssn 123-45-6789 card 4111111111111111 code is 123456", "owner",
                                 VaultClient(client, "fn"))
    assert text == "ssn ⟦vault:ssn⟧ card ⟦vault:card-1111⟧ code is 123456"
    assert [r.label for r in red] == ["ssn", "card-1111"]
    assert client.calls[0] == {"op": "store", "user_id": "owner", "items": [
        {"kind": "ssn", "value": "123-45-6789"}, {"kind": "card", "value": "4111111111111111"}]}
    note = privacy_note(red)
    assert "⟦vault:ssn⟧" in note and "/vault reveal" in note and "123-45-6789" not in note


def test_vault_down_fails_closed():
    for vault in (VaultClient(FakeLambda(fail=True), "fn"), VaultClient(FakeLambda({"ok": False}), "fn"), None):
        text, red = redact_and_store("my ssn is 123-45-6789", "owner", vault)
        assert text == "my ssn is ⟦redacted:ssn⟧" and not red[0].stored
        assert "could NOT be saved" in privacy_note(red)


def test_one_time_codes_are_masked_not_stored():
    client = FakeLambda({"ok": True, "labels": []})
    text, red = redact_and_store("login code: 123456", "owner", VaultClient(client, "fn"))
    assert text == "login code: ⟦redacted:one_time_code⟧" and client.calls == []
    assert "one-time code" in privacy_note(red)


def test_clean_text_is_untouched():
    assert redact_and_store("hello there", "owner", None) == ("hello there", [])
    assert privacy_note([]) == ""
