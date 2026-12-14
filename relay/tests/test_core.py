from datetime import datetime
from zoneinfo import ZoneInfo

from relay.core import (
    Allowlist,
    Attachment,
    build_payload,
    parse_envelope,
    reply_text,
    session_id_for,
    to_signal_styled,
    usable_images,
)

OWNER = "+15551234567"
UUID = "0f1e2d3c-4b5a-6978-8796-a5b4c3d2e1f0"
ALLOW = Allowlist.parse(f'{{"{OWNER}": "owner", "{UUID.upper()}": "owner", "+1bad": "x", "+15557654321": "../evil"}}')


def _event(**envelope):
    return {"envelope": envelope, "account": "+15550000000"}


def test_allowlist_parse_drops_invalid_and_normalizes_uuid():
    assert ALLOW.by_sender == {OWNER: "owner", UUID: "owner"}
    assert Allowlist.parse("not json").by_sender == {}
    assert Allowlist.parse('["a"]').by_sender == {}
    assert ALLOW.recipient_for("owner") == OWNER
    assert ALLOW.recipient_for("nobody") is None
    assert ALLOW.numbers() == [OWNER]


def test_direct_text_from_allowed_number():
    msg, reason = parse_envelope(
        _event(sourceNumber=OWNER, sourceUuid="x", dataMessage={"message": "hi", "timestamp": 5}), ALLOW
    )
    assert reason == "ok" and msg.user_id == "owner" and msg.reply_to == OWNER and msg.text == "hi"


def test_sender_hiding_number_matches_by_uuid():
    msg, _ = parse_envelope(_event(sourceNumber=None, sourceUuid=UUID, dataMessage={"message": "hi"}), ALLOW)
    assert msg.user_id == "owner" and msg.reply_to == UUID


def test_unknown_sender_is_ignored_without_leaking_the_number():
    msg, reason = parse_envelope(_event(sourceNumber="+15559999999", dataMessage={"message": "hi"}), ALLOW)
    assert msg is None and reason.startswith("sender-not-allowed:") and "5559999999" not in reason


def test_groups_receipts_and_empty_messages_are_ignored():
    cases = [
        _event(sourceNumber=OWNER, dataMessage={"message": "hi", "groupInfo": {"groupId": "g"}}),
        _event(sourceNumber=OWNER, receiptMessage={}),
        _event(sourceNumber=OWNER, syncMessage={"sentMessage": {"message": "x"}}),
        _event(sourceNumber=OWNER, dataMessage={"reaction": {}}),
        {"nope": 1},
    ]
    assert [parse_envelope(c, ALLOW)[0] for c in cases] == [None] * 5


def test_image_attachments_are_filtered():
    msg, _ = parse_envelope(_event(sourceNumber=OWNER, dataMessage={"attachments": [
        {"id": "a.jpg", "contentType": "image/jpeg", "size": 1000},
        {"id": "b.pdf", "contentType": "application/pdf", "size": 1000},
        {"id": "c.png", "contentType": "image/png", "size": 9_000_000},
    ]}), ALLOW)
    assert [a.id for a in usable_images(msg.attachments)] == ["a.jpg"]
    assert usable_images((Attachment("z", "image/png", 0),)) == []


def test_session_id_is_daily_and_long_enough():
    tz = ZoneInfo("America/Los_Angeles")
    a = session_id_for("owner", datetime(2026, 12, 14, 23, 59, tzinfo=tz))
    b = session_id_for("owner", datetime(2026, 12, 15, 0, 1, tzinfo=tz))
    assert a != b and a.startswith("signal-owner-20261214-") and len(a) >= 33


def test_payload_and_reply_text():
    msg, _ = parse_envelope(_event(sourceNumber=OWNER, dataMessage={"message": "hi"}), ALLOW)
    payload = build_payload(msg, "s" * 40, [])
    assert payload == {"user_id": "owner", "channel": "signal", "session_id": "s" * 40,
                       "message": "hi", "invocation_type": "message"}
    assert "images" in build_payload(msg, "s", [{"data": "x", "media_type": "image/png"}])
    assert reply_text({"ok": True, "text": " hey "}) == "hey"
    assert reply_text({"ok": False, "error": "AGENT_ERROR"}).startswith("Sorry")


def test_styled_text_turns_headings_bold():
    assert to_signal_styled("## Plan\n- a\n**b**") == "**Plan**\n- a\n**b**"



def test_parse_vault_commands():
    from relay.core import parse_vault_command as p

    assert p("hello /vault") is None and p("/vaulted") is None
    assert p("/vault").op == "help" and p("/VAULT nonsense").op == "help"
    assert p("/vault list").op == "list"
    assert p("/vault reveal SSN 123456").fields == {"label": "ssn", "pin": "123456"}
    assert p("/vault delete card-1111 123456").op == "delete"
    assert p("/vault pin 123456").fields == {"new_pin": "123456"}
    assert p("/vault pin 123456 654321").fields == {"old_pin": "123456", "new_pin": "654321"}
    assert p("/vault add wifi my pass phrase!").fields == {"label": "wifi", "value": "my pass phrase!"}
    assert p("/vault reveal ssn").op == "help"  # missing PIN


def test_format_vault_list():
    from relay.core import VaultCommand, format_vault_reply

    text = format_vault_reply(VaultCommand("list"), {"ok": True, "has_pin": False, "items": [
        {"label": "card-1111", "kind": "card", "masked": "••••1111"}]})
    assert "card-1111 (card) ••••1111" in text and "No PIN yet" in text
