import pytest

from gp_privacy.detect import (
    apply_placeholders,
    find_sensitive,
    iban_ok,
    luhn_ok,
    mask,
    placeholder,
    redact_without_vault,
)


def kinds(text):
    return [(f.kind, f.value) for f in find_sensitive(text)]


@pytest.mark.parametrize("text,expected", [
    ("My SSN is 123-45-6789.", [("ssn", "123-45-6789")]),
    ("ssn 123 45 6789", [("ssn", "123 45 6789")]),
    ("social security number: 123456789", [("ssn", "123456789")]),
    ("my ITIN is 912-70-1234", [("itin", "912-70-1234")]),
    ("card 4111 1111 1111 1111 exp 12/29", [("card", "4111 1111 1111 1111")]),
    ("amex 3782-822463-10005", [("card", "3782-822463-10005")]),
    ("pay to GB82 WEST 1234 5698 7654 32 please", [("iban", "GB82 WEST 1234 5698 7654 32")]),
    ("checking account number is 000123456789", [("bank_account", "000123456789")]),
    ("acct #: 9876543210", [("bank_account", "9876543210")]),
    ("passport no. X12345678", [("passport", "X12345678")]),
    ("My driver's license is D1234-5678", [("drivers_license", "D1234-5678")]),
    ("wifi password is hunter2!", [("password", "hunter2!")]),
    ("my PIN is 4821", [("password", "4821")]),
    ("the password is 'sunshine'", [("password", "sunshine")]),
    ("password: s3cret", [("password", "s3cret")]),
    ("verification code: 482913", [("one_time_code", "482913")]),
    ("key AKIAIOSFODNN7EXAMPLE", [("api_key", "AKIAIOSFODNN7EXAMPLE")]),
    ("token sk-ant-api03-abcdefghijklmnopqrstuvwxyz", [("api_key", "sk-ant-api03-abcdefghijklmnopqrstuvwxyz")]),
])
def test_detects(text, expected):
    assert kinds(text) == expected


@pytest.mark.parametrize("text", [
    "Call me at 415-555-0132 or (415) 555-0132",
    "+1 415 555 0132",
    "Meeting on 2026-12-14 at 10:30",
    "Order #123456789 shipped",  # 9 digits, no SSN keyword
    "It cost $1,234,567.89",
    "000-12-3456 and 666-12-3456 and 123-00-4567",  # invalid SSNs
    "4111 1111 1111 1112",  # fails Luhn
    "I need a new passport soon",
    "my account was hacked",
    "the password is in the drawer",  # "in": too short, no value
    "Maya lives at 123 Main St, Denver CO 80202",
    "zip 94110-1234",
    "Your vault PIN is set.",
    "The password is wrong, try again",
    "my password is sunshine",  # unquoted plain word: too ambiguous
])
def test_ignores_ordinary_text(text):
    assert find_sensitive(text) == [], kinds(text)


def test_multiple_findings_and_placeholders():
    text = "SSN 123-45-6789, card 4111111111111111."
    findings = find_sensitive(text)
    assert [f.kind for f in findings] == ["ssn", "card"]
    out = apply_placeholders(text, [(findings[0], placeholder("ssn")), (findings[1], placeholder("card-1111"))])
    assert out == "SSN ⟦vault:ssn⟧, card ⟦vault:card-1111⟧."
    assert find_sensitive(out) == []  # idempotent


def test_card_wins_over_bank_account_overlap():
    assert kinds("account 4111111111111111") == [("card", "4111111111111111")]


def test_fail_closed_redaction():
    text, findings = redact_without_vault("my ssn is 123-45-6789 and code is 123456")
    assert text == "my ssn is ⟦redacted:ssn⟧ and code is 123456"
    text, _ = redact_without_vault("login code: 123456")
    assert text == "login code: ⟦redacted:one_time_code⟧"
    assert [f.stored for f in findings] == [True]


def test_private_key_block():
    key = "-----BEGIN OPENSSH PRIVATE KEY-----\nb3BlbnNzaC1rZXk\n-----END OPENSSH PRIVATE KEY-----"
    assert kinds(f"here:\n{key}\nthanks") == [("private_key", key)]


def test_validators_and_mask():
    assert luhn_ok("4111111111111111") and not luhn_ok("4111111111111112")
    assert iban_ok("GB82WEST12345698765432") and not iban_ok("GB82WEST12345698765433")
    assert mask("card", "4111 1111 1111 1111") == "••••1111"
    assert mask("ssn", "123-45-6789") == "••••"
