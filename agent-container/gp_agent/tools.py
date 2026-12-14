"""Andy's tools: reminders and explicit memory edits.

Tools are built per turn, bound to that turn's validated ``user_id``; the model
never supplies a user id, so it cannot read or change another user's data.

Actions that change state are gated on the *user's own message* for this turn
(:class:`Permissions`), not on the model's judgement: text the model was shown
(a memory, later an email or web page) can never schedule a reminder or delete
a memory by itself.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Callable, Optional

from strands import tool

from .memory import MemoryContextRecord
from .scheduling import ReminderScheduler, validate_schedule_expression

logger = logging.getLogger("gp_agent.tools")

_REMEMBER_RE = re.compile(
    r"\b(remember|memori[sz]e|note (that|this|down)|keep in mind|don'?t forget|make a note|save (that|this))\b",
    re.IGNORECASE,
)
_FORGET_RE = re.compile(
    r"\b(forget|delete|erase|remove|wipe|stop remembering|don'?t remember)\b", re.IGNORECASE
)
_SCHEDULE_RE = re.compile(
    r"\b(remind|reminders?|schedule|nudge|notify|alert me|ping me|wake me|cancel|every (day|morning|night|evening|week|weekday|monday|tuesday|wednesday|thursday|friday|saturday|sunday)|daily|weekly|nightly)\b",
    re.IGNORECASE,
)
# Phase 4 replaces this with Presidio + the vault; until then, refuse to store
# anything shaped like an SSN, card or long account number.
_SENSITIVE_NUMBER_RE = re.compile(r"\b\d{3}-\d{2}-\d{4}\b|\b(?:\d[ -]?){9,19}\b")

CATEGORIES = ("person", "preference", "health", "work", "place", "routine", "plan", "other")


@dataclass(frozen=True)
class Permissions:
    """What the user's own message unlocks this turn."""

    schedule: bool = False
    remember: bool = False
    forget: bool = False

    @classmethod
    def from_user_message(cls, message: str) -> "Permissions":
        text = message or ""
        return cls(
            schedule=bool(_SCHEDULE_RE.search(text)),
            remember=bool(_REMEMBER_RE.search(text)),
            forget=bool(_FORGET_RE.search(text)),
        )


@dataclass
class TurnContext:
    """Everything a tool may touch during one turn."""

    user_id: str
    now: datetime  # aware, in the user's timezone
    permissions: Permissions
    memory: Any
    scheduler: Optional[ReminderScheduler]
    search: Callable[[str], list[MemoryContextRecord]]
    vault: Any = None  # gp_privacy.vault.VaultClient (store/list only)
    actions: list[str] = field(default_factory=list)  # audit trail for metadata/logs

    def count(self, action: str) -> int:
        return sum(1 for a in self.actions if a == action)


def _not_requested(what: str) -> str:
    return (
        f"Not allowed: the user did not ask to {what} in their message. "
        "Ask them to confirm in their own words first."
    )


def build_tools(ctx: TurnContext) -> list[Any]:
    """Create this turn's tools, bound to ``ctx``."""

    @tool
    def schedule_reminder(when: str, task: str) -> str:
        """Schedule a reminder that Andy will send the user later.

        Only call this when the user asked for a reminder. Times are the user's
        LOCAL time (see the current time in the message context).

        Args:
            when: For a one-off, at(YYYY-MM-DDTHH:MM:SS) in local time, strictly in
                the future. For a recurring reminder, cron(minutes hours
                day-of-month month day-of-week year) in local time, for example
                cron(0 9 ? * MON-FRI *) for weekdays at 9:00.
            task: Short snake_case label for what to remind about, e.g. call_maya.
        """
        if not ctx.permissions.schedule:
            return _not_requested("set a reminder")
        if ctx.scheduler is None:
            return "Reminders are not configured right now."
        error = validate_schedule_expression(when, now=ctx.now)
        if error:
            return f"Invalid time: {error}"
        label = re.sub(r"[^a-z0-9_]+", "_", task.strip().lower()).strip("_") or "reminder"
        if not ctx.scheduler.create_schedule(
            user_id=ctx.user_id, schedule_expression=when.strip(), task=label
        ):
            return "Failed to create the reminder; tell the user it didn't work."
        ctx.actions.append("schedule")
        return f"Reminder scheduled: {label} at {when.strip()} ({ctx.scheduler.timezone_name})."

    @tool
    def list_reminders() -> str:
        """List the user's pending reminders with their ids."""
        if ctx.scheduler is None:
            return "Reminders are not configured right now."
        reminders = ctx.scheduler.list_reminders(ctx.user_id)
        if not reminders:
            return "No pending reminders."
        return "\n".join(f"- id={r.name} task={r.task} when={r.expression} ({r.timezone})" for r in reminders)

    @tool
    def cancel_reminder(reminder_id: str) -> str:
        """Cancel one of the user's reminders. Get the id from list_reminders first.

        Args:
            reminder_id: The id shown by list_reminders.
        """
        if not ctx.permissions.schedule:
            return _not_requested("cancel a reminder")
        if ctx.scheduler is None:
            return "Reminders are not configured right now."
        if not ctx.scheduler.delete_reminder(ctx.user_id, reminder_id.strip()):
            return "No such reminder (check list_reminders)."
        ctx.actions.append("cancel")
        return "Reminder cancelled."

    @tool
    def remember(fact: str, category: str = "other") -> str:
        """Save a durable fact the user explicitly asked you to remember.

        Args:
            fact: One self-contained sentence in the third person, e.g.
                "The user's dentist is Dr. Lee."
            category: One of person, preference, health, work, place, routine,
                plan, other.
        """
        if not ctx.permissions.remember:
            return _not_requested("remember something")
        if _SENSITIVE_NUMBER_RE.search(fact):
            return (
                "Refused: that looks like an ID, card or account number. Don't store it; "
                "tell the user sensitive numbers aren't kept yet."
            )
        cat = category.strip().lower() if category.strip().lower() in CATEGORIES else "other"
        if not ctx.memory.remember(ctx.user_id, fact.strip(), category=cat):
            return "Saving failed; tell the user it didn't work."
        ctx.actions.append("remember")
        return "Saved."

    @tool
    def search_memories(query: str) -> str:
        """Look up what you remember about the user, with ids (needed to forget).

        Args:
            query: What to look for, e.g. "sister" or "diet".
        """
        records = ctx.search(query)
        if not records:
            return "Nothing found."
        return "\n".join(f"- id={r.record_id} {r.content}" for r in records[:15] if r.record_id)

    @tool
    def forget_memory(memory_ids: list[str]) -> str:
        """Delete stored memories the user asked you to forget. Find them with
        search_memories first and pass EVERY matching id, including duplicates
        and paraphrases of the same fact.

        Args:
            memory_ids: The ids shown by search_memories.
        """
        if not ctx.permissions.forget:
            return _not_requested("forget something")
        deleted = sum(1 for mid in memory_ids[:50] if ctx.memory.forget(ctx.user_id, str(mid).strip()))
        if not deleted:
            return "Couldn't delete those memories (check the ids with search_memories)."
        ctx.actions.extend(["forget"] * deleted)
        missed = len(memory_ids) - deleted
        return f"Forgotten: {deleted} memor{'y' if deleted == 1 else 'ies'}." + (
            f" {missed} id(s) were not found." if missed else ""
        )

    @tool
    def vault_items() -> str:
        """List what is in the user's encrypted vault: labels and kinds only (card
        and bank labels end in the last four digits). You can never see values."""
        if ctx.vault is None:
            return "The vault is not configured."
        result = ctx.vault.call("list", ctx.user_id)
        if not result.get("ok"):
            return "The vault is unavailable right now."
        items = result.get("items") or []
        lines = [f"- ⟦vault:{i['label']}⟧ ({i['kind']}, {i['masked']})" for i in items]
        pin = "PIN set" if result.get("has_pin") else "no PIN yet (/vault pin <6+ digits>)"
        return ("\n".join(lines) or "The vault is empty.") + f"\nVault {pin}."

    return [schedule_reminder, list_reminders, cancel_reminder, remember, search_memories, forget_memory, vault_items]
