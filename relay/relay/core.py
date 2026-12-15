"""Pure relay logic: allowlist, inbound parsing, sessions, payloads.

Nothing here does I/O, so it is fully unit-tested. Phone numbers and message
text are personal data: helpers here never log them.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Optional
from zoneinfo import ZoneInfo

E164_RE = re.compile(r"^\+[1-9]\d{6,14}$")
UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.I)
USER_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")

# Image types the agent accepts, and Bedrock's per-image size limit.
IMAGE_TYPES = frozenset({"image/jpeg", "image/png", "image/gif", "image/webp"})
MAX_IMAGE_BYTES = 3_750_000
MAX_IMAGES = 4
MAX_TEXT_CHARS = 8000


def sender_key(value: str) -> str:
    """Short, non-reversible label for logs (never log the number itself)."""
    return hashlib.sha256((value or "").encode()).hexdigest()[:8]


@dataclass(frozen=True)
class Allowlist:
    """Signal senders allowed to talk to Andy, mapped to internal user ids.

    Keys are E.164 numbers or Signal account UUIDs (senders who hide their
    number arrive with a UUID only).
    """

    by_sender: dict[str, str] = field(default_factory=dict)

    @classmethod
    def parse(cls, raw: Optional[str]) -> "Allowlist":
        """Parse ``{"+15551234567": "owner", ...}``; invalid entries are dropped."""
        try:
            data = json.loads(raw or "{}")
        except ValueError:
            return cls()
        if not isinstance(data, dict):
            return cls()
        entries: dict[str, str] = {}
        for sender, user_id in data.items():
            sender = str(sender).strip()
            if not (E164_RE.match(sender) or UUID_RE.match(sender)):
                continue
            if not isinstance(user_id, str) or not USER_ID_RE.match(user_id):
                continue
            entries[sender.lower() if UUID_RE.match(sender) else sender] = user_id
        return cls(entries)

    def user_for(self, number: Optional[str], uuid: Optional[str]) -> Optional[str]:
        if number and number in self.by_sender:
            return self.by_sender[number]
        if uuid and uuid.lower() in self.by_sender:
            return self.by_sender[uuid.lower()]
        return None

    def recipient_for(self, user_id: str) -> Optional[str]:
        """The Signal address to deliver to (prefers a phone number)."""
        candidates = [s for s, u in self.by_sender.items() if u == user_id]
        candidates.sort(key=lambda s: 0 if s.startswith("+") else 1)
        return candidates[0] if candidates else None

    def numbers(self) -> list[str]:
        return [s for s in self.by_sender if s.startswith("+")]

    def __len__(self) -> int:
        return len(self.by_sender)


@dataclass(frozen=True)
class Attachment:
    id: str
    content_type: str
    size: int


@dataclass(frozen=True)
class InboundMessage:
    """A direct message from an allowlisted sender."""

    user_id: str
    reply_to: str  # the sender's number or UUID, as received
    text: str
    attachments: tuple[Attachment, ...]
    timestamp: int


def parse_envelope(event: dict[str, Any], allowlist: Allowlist) -> tuple[Optional[InboundMessage], str]:
    """Turn one websocket event into an :class:`InboundMessage`.

    Returns ``(message, reason)``: ``message`` is ``None`` when the event is
    not something to answer, and ``reason`` says why (for logs, content-free).
    """
    envelope = event.get("envelope") if isinstance(event, dict) else None
    if not isinstance(envelope, dict):
        return None, "no-envelope"
    data = envelope.get("dataMessage")
    if not isinstance(data, dict):
        # receipts, typing indicators, sync messages from linked devices...
        return None, "not-a-data-message"
    if data.get("groupInfo") or data.get("groupV2"):
        return None, "group-message"
    number = envelope.get("sourceNumber") or (
        envelope.get("source") if E164_RE.match(str(envelope.get("source") or "")) else None
    )
    uuid = envelope.get("sourceUuid") or (
        envelope.get("source") if UUID_RE.match(str(envelope.get("source") or "")) else None
    )
    user_id = allowlist.user_for(number, uuid)
    if user_id is None:
        return None, f"sender-not-allowed:{sender_key(uuid or number or '')}"
    text = str(data.get("message") or "")[:MAX_TEXT_CHARS]
    attachments = tuple(
        Attachment(str(a.get("id")), str(a.get("contentType", "")).lower(), int(a.get("size") or 0))
        for a in data.get("attachments") or []
        if isinstance(a, dict) and a.get("id")
    )
    if not text.strip() and not attachments:
        return None, "empty"  # reactions, deletes, stickers...
    return (
        InboundMessage(
            user_id=user_id,
            reply_to=number or uuid,
            text=text,
            attachments=attachments,
            timestamp=int(data.get("timestamp") or envelope.get("timestamp") or 0),
        ),
        "ok",
    )


def usable_images(attachments: tuple[Attachment, ...]) -> list[Attachment]:
    """Attachments worth fetching and passing to the model."""
    return [
        a for a in attachments if a.content_type in IMAGE_TYPES and 0 < a.size <= MAX_IMAGE_BYTES
    ][:MAX_IMAGES]


def session_id_for(user_id: str, now: datetime) -> str:
    """One conversation per user per local day.

    AgentCore requires runtimeSessionId to be at least 33 characters, so a
    short hash is appended. The date makes history reset overnight.
    """
    day = now.strftime("%Y%m%d")
    digest = hashlib.sha256(f"{user_id}|{day}".encode()).hexdigest()[:16]
    return f"signal-{user_id}-{day}-{digest}"


def build_payload(message: InboundMessage, session_id: str, images: list[dict[str, str]]) -> dict[str, Any]:
    """The AgentCore runtime invocation payload."""
    payload: dict[str, Any] = {
        "user_id": message.user_id,
        "channel": "signal",
        "session_id": session_id,
        "message": message.text,
        "invocation_type": "message",
    }
    if images:
        payload["images"] = images
    return payload


def reply_notices(body: dict[str, Any]) -> list[str]:
    """Runtime notices (sign-in links, emails awaiting ✅): sent verbatim."""
    if not body.get("ok") or not isinstance(body.get("notices"), list):
        return []
    return [str(n).strip() for n in body["notices"][:5] if str(n).strip()]


def reply_text(body: dict[str, Any]) -> str:
    """What to send back for a runtime response envelope."""
    if body.get("ok"):
        return str(body.get("text") or "").strip()
    return "Sorry, something went wrong on my side. Please try again in a moment."


_HEADING_RE = re.compile(r"(?m)^#{1,6}\s+(.+)$")


def to_signal_styled(text: str) -> str:
    """Adapt model markdown to signal-cli's styled text mode.

    Styled mode renders **bold**, *italic*, ~strike~ and `mono`; headings are
    turned into bold lines, and anything else stays as plain text.
    """
    return _HEADING_RE.sub(lambda m: f"**{m.group(1).strip()}**", text or "").strip()


def local_now(tz_name: str) -> datetime:
    return datetime.now(ZoneInfo(tz_name))


# -- /vault commands (handled by the relay; never reach the model) -------------
VAULT_HELP = (
    "🔐 Vault commands:\n"
    "/vault list: what's stored (labels only)\n"
    "/vault reveal <label> <PIN>: show a value (deleted from this chat after 2 minutes)\n"
    "/vault add <label> <value>: store something by hand\n"
    "/vault delete <label> <PIN>\n"
    "/vault pin <new PIN>: set a 6–12 digit PIN (change: /vault pin <old> <new>)\n\n"
    "Sensitive numbers you send in chat (SSN, cards, accounts, passport...) are saved here "
    "automatically. Tip: turn on disappearing messages for this chat, since your PIN stays in your own history."
)

_VAULT_ERRORS = {
    "NO_PIN": "Set a vault PIN first: /vault pin <6–12 digits>",
    "BAD_PIN": "Wrong PIN.",
    "LOCKED": "Too many wrong PINs: the vault is locked for an hour.",
    "NOT_FOUND": "Nothing stored under that label. Send /vault list.",
    "WEAK_PIN": "The PIN must be 6–12 digits.",
    "NEED_OLD_PIN": "A PIN is already set. To change it: /vault pin <old> <new>",
    "INVALID_INPUT": "Labels are lowercase letters, digits, - and _ (up to 40).",
    "LABEL_TAKEN": "That label is already used. Pick another, or delete the old one first: /vault delete <label> <PIN>",
}

REVEAL_DELETE_SECONDS = 120


@dataclass(frozen=True)
class VaultCommand:
    op: str  # help, list, add, reveal, delete, set_pin
    fields: dict[str, str] = field(default_factory=dict)


def parse_vault_command(text: str) -> Optional[VaultCommand]:
    """``None`` unless the message is a /vault command (case-insensitive)."""
    stripped = (text or "").strip()
    if not re.match(r"(?i)^/vault(\s|$)", stripped):
        return None
    parts = stripped.split()
    sub = parts[1].lower() if len(parts) > 1 else "help"
    args = parts[2:]
    if sub == "list" and not args:
        return VaultCommand("list")
    if sub == "add" and len(args) >= 2:
        value = stripped.split(None, 3)[3]
        return VaultCommand("add", {"label": args[0].lower(), "value": value})
    if sub in ("reveal", "show", "get") and len(args) == 2:
        return VaultCommand("reveal", {"label": args[0].lower(), "pin": args[1]})
    if sub in ("delete", "remove") and len(args) == 2:
        return VaultCommand("delete", {"label": args[0].lower(), "pin": args[1]})
    if sub == "pin" and len(args) == 1:
        return VaultCommand("set_pin", {"new_pin": args[0]})
    if sub == "pin" and len(args) == 2:
        return VaultCommand("set_pin", {"old_pin": args[0], "new_pin": args[1]})
    return VaultCommand("help")


def format_vault_reply(command: VaultCommand, result: dict[str, Any]) -> str:
    if command.op == "help":
        return VAULT_HELP
    if not result.get("ok"):
        return _VAULT_ERRORS.get(str(result.get("error")), "The vault is unavailable right now. Try again in a minute.")
    if command.op == "list":
        items = result.get("items") or []
        lines = [f"• {i['label']} ({i['kind'].replace('_', ' ')}) {i['masked']}" for i in items]
        pin = "" if result.get("has_pin") else "\nNo PIN yet: /vault pin <6–12 digits>"
        return ("🔐 Vault:\n" + "\n".join(lines) if lines else "🔐 The vault is empty.") + pin
    if command.op == "add":
        return f"🔐 Stored as {result.get('label')}. Andy will only ever see ⟦vault:{result.get('label')}⟧."
    if command.op == "reveal":
        return (f"🔐 {command.fields['label']}: {result.get('value')}\n"
                f"(This message deletes itself in {REVEAL_DELETE_SECONDS // 60} minutes.)")
    if command.op == "delete":
        return f"🔐 Deleted {command.fields['label']}."
    if command.op == "set_pin":
        return "🔐 Vault PIN set."
    return VAULT_HELP
