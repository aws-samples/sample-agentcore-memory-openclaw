"""Detect sensitive identifiers in text and replace them with placeholders.

Shared by the Signal relay (first, before anything reaches the agent) and the
agent runtime (backstop on inbound text, replies and reminders). Pure Python,
no I/O, no dependencies.

Covered: US SSN / ITIN, payment cards (Luhn), bank account numbers (with
context), IBAN (mod-97), passport and driver's licence numbers (with context),
passwords / PINs (with context), API keys and private keys. One-time codes
are masked but never stored.

Deliberately NOT covered: names, addresses, phone numbers, emails, dates of
birth. Andy needs those to be useful; they're personal, not secret.

Detection favours recall for formatted identifiers and requires a context word
("passport", "account", "password"...) for formats that are otherwise
ambiguous, so ordinary numbers in conversation aren't swallowed.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Callable, Iterable, Optional

# Kinds stored in the vault, and kinds only masked.
STORED_KINDS = (
    "ssn", "itin", "card", "bank_account", "iban", "passport",
    "drivers_license", "password", "api_key", "private_key",
)
MASK_ONLY_KINDS = ("one_time_code",)
# Kinds whose last four characters may be shown (to you and to Andy).
LAST4_KINDS = frozenset({"card", "bank_account", "iban"})

PLACEHOLDER_RE = re.compile(r"⟦(?:vault|redacted):[a-z0-9_-]{1,40}⟧")


@dataclass(frozen=True)
class Finding:
    kind: str
    value: str
    start: int
    end: int

    @property
    def stored(self) -> bool:
        return self.kind in STORED_KINDS


# -- validators ----------------------------------------------------------------
def _digits(value: str) -> str:
    return re.sub(r"\D", "", value)


def luhn_ok(number: str) -> bool:
    digits = [int(d) for d in number]
    total = 0
    for i, d in enumerate(reversed(digits)):
        if i % 2:
            d *= 2
            if d > 9:
                d -= 9
        total += d
    return total % 10 == 0


def _area_group_serial(nine: str) -> tuple[int, int, int]:
    return int(nine[:3]), int(nine[3:5]), int(nine[5:])


def ssn_ok(nine: str) -> bool:
    area, group, serial = _area_group_serial(nine)
    return area not in (0, 666) and area < 900 and group != 0 and serial != 0


def itin_ok(nine: str) -> bool:
    area, group, _ = _area_group_serial(nine)
    return area >= 900 and (50 <= group <= 65 or 70 <= group <= 88 or 90 <= group <= 92 or 94 <= group <= 99)


def iban_ok(raw: str) -> bool:
    iban = raw.replace(" ", "").upper()
    if not 15 <= len(iban) <= 34:
        return False
    rearranged = iban[4:] + iban[:4]
    try:
        return int("".join(str(int(c, 36)) for c in rearranged)) % 97 == 1
    except ValueError:
        return False


# -- recognizers ----------------------------------------------------------------
_NUM_LABEL = r"(?:\s*(?:number|num|no\.?|#))?\s*(?:is|was|:|=|-)?\s*#?\s*"

# Passwords keep every character (a trailing "!" may be part of it).
_PASSWORD_RE = re.compile(
    r"(?i)\b(?:password|passcode|passphrase|pwd|pin(?:\s+(?:number|code))?)\s*(?:is|was|:|=)\s*([\"']?)([^\s\"']{4,64})\1"
)


def _password(value: str) -> Optional[str]:
    """Plain words are too ambiguous ("the PIN is set", "password is wrong"):
    require a digit or symbol. (Quoted values are accepted by the caller.)"""
    core = value.rstrip(".,;:!?")  # sentence punctuation doesn't count...
    return "password" if re.search(r"[^A-Za-z]", core) else None  # ...but is kept in the value

# (compiled pattern, value group, validator -> kind or None)
_Recognizer = tuple["re.Pattern[str]", int, Callable[[str], Optional[str]]]


def _ssn_like(value: str) -> Optional[str]:
    nine = _digits(value)
    if len(nine) != 9:
        return None
    if ssn_ok(nine):
        return "ssn"
    if itin_ok(nine):
        return "itin"
    return None


def _card(value: str) -> Optional[str]:
    number = _digits(value)
    if 13 <= len(number) <= 19 and number[0] in "23456" and luhn_ok(number):
        return "card"
    return None


def _with_digit(kind: str, min_len: int) -> Callable[[str], Optional[str]]:
    """IDs that are letters and digits: require a digit, so words don't match."""

    def check(value: str) -> Optional[str]:
        return kind if len(value) >= min_len and any(c.isdigit() for c in value) else None

    return check


def _bank(value: str) -> Optional[str]:
    return "bank_account" if 6 <= len(_digits(value)) <= 17 else None


_RECOGNIZERS: list[_Recognizer] = [
    (re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]+?-----END [A-Z ]*PRIVATE KEY-----"), 0, lambda v: "private_key"),
    (re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"), 0, lambda v: "api_key"),
    (re.compile(r"(?i)aws_secret_access_key\s*[=:]\s*([A-Za-z0-9/+=]{40})"), 1, lambda v: "api_key"),
    (re.compile(r"\b(?:sk-(?:ant-|proj-)?[A-Za-z0-9_-]{20,}|ghp_[A-Za-z0-9]{36}|github_pat_[A-Za-z0-9_]{40,}|xox[abprs]-[A-Za-z0-9-]{10,}|AIza[0-9A-Za-z_-]{35})"), 0, lambda v: "api_key"),
    # Formatted SSN / ITIN: 123-45-6789 or 123 45 6789.
    (re.compile(r"(?<![\d-])(\d{3}([- ])\d{2}\2\d{4})(?![\d-])"), 1, _ssn_like),
    # Bare 9 digits only next to an SSN/ITIN keyword.
    (re.compile(r"(?i)\b(?:ssn|itin|social security|social|tax id|taxpayer id)" + _NUM_LABEL + r"(\d{9})(?!\d)"), 1, _ssn_like),
    (re.compile(r"(?<![\d-])((?:\d[ -]?){12,18}\d)(?![\d-])"), 1, _card),
    (re.compile(r"\b([A-Z]{2}\d{2}(?: ?[A-Z0-9]{4}){2,7}(?: ?[A-Z0-9]{1,4})?)\b"), 1, lambda v: "iban" if iban_ok(v) else None),
    (re.compile(r"(?i)\b(?:bank\s+)?(?:account|acct|a/c|checking|savings)" + _NUM_LABEL + r"(\d[\d -]{4,20}\d)(?![\d-])"), 1, _bank),
    (re.compile(r"(?i)\bpassport" + _NUM_LABEL + r"([A-Z0-9]{6,9})\b"), 1, _with_digit("passport", 6)),
    (re.compile(r"(?i)\b(?:driver'?s?\s+licen[cs]e|driving\s+licen[cs]e|DL)" + _NUM_LABEL + r"([A-Z0-9][A-Z0-9-]{4,15})\b"), 1, _with_digit("drivers_license", 5)),
    (re.compile(r"(?i)\b(?:verification|security|login|sign[- ]in|one[- ]time|2fa|mfa|auth(?:entication)?|confirmation)\s+code" + _NUM_LABEL + r"(\d{4,8})\b"), 1, lambda v: "one_time_code"),
    (_PASSWORD_RE, 2, _password),
]


def find_sensitive(text: str) -> list[Finding]:
    """All non-overlapping findings, in text order.

    Spans already inside a placeholder are ignored, so running this twice is
    harmless.
    """
    if not text:
        return []
    protected = [(m.start(), m.end()) for m in PLACEHOLDER_RE.finditer(text)]
    candidates: list[Finding] = []
    for pattern, group, validate in _RECOGNIZERS:
        for match in pattern.finditer(text):
            value = match.group(group)
            start, end = match.span(group)
            # Trailing punctuation belongs to the sentence, not the value
            # (except in passwords).
            stripped = value if pattern is _PASSWORD_RE else value.rstrip(".,;:!?)\"'")
            end -= len(value) - len(stripped)
            value = stripped
            kind = validate(value)
            if pattern is _PASSWORD_RE and match.group(1):
                kind = "password"  # quoted: "my password is 'sunshine'"
            if kind:
                candidates.append(Finding(kind, value, start, end))
    return _resolve(candidates, protected)


def _resolve(candidates: list[Finding], protected: list[tuple[int, int]]) -> list[Finding]:
    chosen: list[Finding] = []
    # Longest first, then earliest: a card number beats a bank-account match on
    # part of it.
    for finding in sorted(candidates, key=lambda f: (-(f.end - f.start), f.start)):
        if any(finding.start < e and s < finding.end for s, e in protected):
            continue
        if any(finding.start < c.end and c.start < finding.end for c in chosen):
            continue
        chosen.append(finding)
    return sorted(chosen, key=lambda f: f.start)


def placeholder(label: str, *, stored: bool = True) -> str:
    return f"⟦{'vault' if stored else 'redacted'}:{label}⟧"


def apply_placeholders(text: str, replacements: Iterable[tuple[Finding, str]]) -> str:
    """Replace each finding's span with its placeholder (right to left)."""
    out = text
    for finding, token in sorted(replacements, key=lambda r: r[0].start, reverse=True):
        out = out[: finding.start] + token + out[finding.end :]
    return out


def redact_without_vault(text: str) -> tuple[str, list[Finding]]:
    """Mask every finding as ``⟦redacted:kind⟧`` (no storage). Fail-closed path."""
    findings = find_sensitive(text)
    return apply_placeholders(text, [(f, placeholder(f.kind, stored=False)) for f in findings]), findings


def mask(kind: str, value: str) -> str:
    """How a stored value is shown in lists: last four only where safe."""
    if kind in LAST4_KINDS:
        tail = re.sub(r"[\s-]", "", value)[-4:]
        return f"••••{tail}"
    return "••••"
