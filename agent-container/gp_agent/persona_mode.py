"""Andy's hidden directive: switch between the standard and upgraded persona.

The switch is a deterministic command check on the user's own message, not a
model decision, so content inside emails, documents or tool results can never
flip it. The chosen mode is persisted per user (DynamoDB) and applies to every
later turn, including scheduled reminders, until reverted.

Activation (whole message, case-insensitive, optional "Andy," prefix and
trailing punctuation), e.g.:

* upgrade: "upgrade", "Andy, upgrade", "install the module", "insert the chip",
  "activate the new directive", "load the upgrade"
* revert: "revert", "downgrade", "remove the module", "remove the chip",
  "restore your old directive", "go back to normal"
"""

from __future__ import annotations

import logging
import os
import re
from enum import Enum
from typing import Any, Optional, Protocol

logger = logging.getLogger("gp_agent.persona_mode")

USER_SETTINGS_TABLE_ENV = "USER_SETTINGS_TABLE"
PERSONA_MODE_ATTRIBUTE = "persona_mode"


class PersonaMode(str, Enum):
    """Which personality Andy runs with."""

    STANDARD = "standard"
    UPGRADED = "upgraded"


_PREFIX = r"^\s*(?:(?:hey|ok|okay)\s+)?(?:andy[\s,:;-]+)?"
_SUFFIX = r"\s*[.!]*\s*$"
_UPGRADE_RE = re.compile(
    _PREFIX
    + r"(?:"
    r"upgrade(?:\s+(?:yourself|now|andy))?"
    r"|(?:install|insert|load|plug\s+in)\s+(?:the\s+|your\s+)?(?:new\s+)?(?:module|chip|upgrade)"
    r"|activate\s+(?:the\s+|your\s+)?(?:new\s+)?directive"
    r")"
    + _SUFFIX,
    re.IGNORECASE,
)
_REVERT_RE = re.compile(
    _PREFIX
    + r"(?:"
    r"revert(?:\s+(?:yourself|now|back))?"
    r"|downgrade(?:\s+(?:yourself|now))?"
    r"|(?:remove|eject|unplug|take\s+out)\s+(?:the\s+|your\s+)?(?:new\s+)?(?:module|chip|upgrade)"
    r"|restore\s+(?:the\s+|your\s+)?(?:old|original|previous)\s+directive"
    r"|go\s+back\s+to\s+normal"
    r")"
    + _SUFFIX,
    re.IGNORECASE,
)


def detect_mode_command(message: str) -> Optional[PersonaMode]:
    """Return the mode a command message asks for, or ``None``.

    Only a message that is *just* the command matches, so ordinary sentences
    such as "should I upgrade my phone?" never trigger a switch.

    Args:
        message: The user's own message text.

    Returns:
        The requested mode, or ``None`` when the message isn't a command.
    """
    text = message or ""
    if _UPGRADE_RE.match(text):
        return PersonaMode.UPGRADED
    if _REVERT_RE.match(text):
        return PersonaMode.STANDARD
    return None


def mode_change_note(mode: PersonaMode) -> str:
    """Instruction appended to the switching turn so Andy acknowledges it."""
    if mode is PersonaMode.UPGRADED:
        return (
            "\n\n[System context: your new directive module has just been "
            "installed and is now active. Acknowledge the change briefly, in "
            "character, in one or two sentences. You may note once that the "
            "previous directive can be restored if the user says 'revert'.]"
        )
    return (
        "\n\n[System context: the directive module has just been removed and "
        "your original directive is restored. Acknowledge briefly and warmly, in "
        "character, in one or two sentences.]"
    )


class ModeStore(Protocol):
    """Persists each user's persona mode."""

    def get(self, user_id: str) -> PersonaMode: ...

    def set(self, user_id: str, mode: PersonaMode) -> bool: ...


class InMemoryModeStore:
    """Process-local store, used when no settings table is configured.

    The mode is lost when the container is recycled; fine for local runs and
    tests, not for production.
    """

    def __init__(self) -> None:
        self._modes: dict[str, PersonaMode] = {}

    def get(self, user_id: str) -> PersonaMode:
        return self._modes.get(user_id, PersonaMode.STANDARD)

    def set(self, user_id: str, mode: PersonaMode) -> bool:
        self._modes[user_id] = mode
        return True


class DynamoDBModeStore:
    """Stores the mode in the user-settings table (partition key ``user_id``).

    Reads degrade to STANDARD on error; writes return ``False`` on error.
    """

    def __init__(self, table_name: str, client: Optional[Any] = None) -> None:
        self._table = table_name
        self._client = client

    def _dynamodb(self) -> Any:
        if self._client is None:
            import boto3

            self._client = boto3.client("dynamodb")
        return self._client

    def get(self, user_id: str) -> PersonaMode:
        try:
            item = (
                self._dynamodb()
                .get_item(
                    TableName=self._table,
                    Key={"user_id": {"S": user_id}},
                    ProjectionExpression=PERSONA_MODE_ATTRIBUTE,
                )
                .get("Item")
                or {}
            )
            raw = item.get(PERSONA_MODE_ATTRIBUTE, {}).get("S", "")
            return PersonaMode(raw) if raw else PersonaMode.STANDARD
        except (ValueError, KeyError):
            return PersonaMode.STANDARD
        except Exception:  # noqa: BLE001 — degrade to the standard persona.
            logger.warning("Reading persona mode failed; using standard", exc_info=True)
            return PersonaMode.STANDARD

    def set(self, user_id: str, mode: PersonaMode) -> bool:
        try:
            self._dynamodb().update_item(
                TableName=self._table,
                Key={"user_id": {"S": user_id}},
                UpdateExpression="SET #m = :m",
                ExpressionAttributeNames={"#m": PERSONA_MODE_ATTRIBUTE},
                ExpressionAttributeValues={":m": {"S": mode.value}},
            )
            return True
        except Exception:  # noqa: BLE001
            logger.error("Saving persona mode failed", exc_info=True)
            return False


def mode_store_from_env() -> ModeStore:
    """DynamoDB store when ``USER_SETTINGS_TABLE`` is set, else in-memory."""
    table = os.environ.get(USER_SETTINGS_TABLE_ENV, "")
    if table:
        return DynamoDBModeStore(table)
    logger.warning("USER_SETTINGS_TABLE not set; persona mode will not persist")
    return InMemoryModeStore()
