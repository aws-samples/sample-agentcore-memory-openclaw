"""Reminders via EventBridge Scheduler.

The agent creates reminders through its ``schedule_reminder`` tool (see
:mod:`gp_agent.tools`). Each reminder is a schedule in a dedicated group whose
target is the cron Lambda. When it fires, the Lambda re-invokes the runtime
(``invocation_type="cron"``), which writes the reminder text and queues it for
the Signal relay.

Times are the user's local wall-clock times: every schedule carries
``ScheduleExpressionTimezone`` (e.g. ``America/Los_Angeles``), so EventBridge
handles daylight saving.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Optional
from zoneinfo import ZoneInfo

from .config import (
    CRON_INVOKER_FUNCTION_ARN_ENV,
    CRON_SCHEDULER_GROUP_ENV,
    CRON_SCHEDULER_ROLE_ARN_ENV,
    DEFAULT_TIMEZONE,
)

logger = logging.getLogger("gp_agent.scheduling")

MAX_SCHEDULE_NAME_LENGTH = 64
SCHEDULE_NAME_PREFIX = "gp"

# A generic proactive check (no specific requested task). It may yield nothing;
# any other task_type is an explicit reminder that must always deliver.
SWEEP_TASK_TYPE = "scheduled_check"
# Sentinel the model emits on a sweep when nothing is due; mapped to "".
NOTHING_DUE_SENTINEL = "NOTHING_DUE"

_AT_FORMAT = "%Y-%m-%dT%H:%M:%S"


# =============================================================================
# Names and expressions (pure)
# =============================================================================
def _slugify_schedule_token(value: str) -> str:
    """Reduce a string to the Scheduler name charset ``[0-9a-zA-Z-_.]``."""
    return re.sub(r"[^0-9a-zA-Z._-]+", "-", (value or "").strip()).strip("-")


def schedule_name_prefix(user_id: str) -> str:
    """Prefix shared by all of one user's schedules (for listing)."""
    return f"{SCHEDULE_NAME_PREFIX}-{_slugify_schedule_token(user_id) or 'user'}-"


def derive_schedule_name(user_id: str, task: str, schedule_expression: str) -> str:
    """Deterministic name, unique per user + task + time.

    The same reminder requested twice maps to the same schedule (no duplicate),
    while the same task at two different times gets two schedules.

    Returns:
        A name matching ``[0-9a-zA-Z-_.]{1,64}``.
    """
    digest = hashlib.sha256(f"{task}|{schedule_expression}".encode()).hexdigest()[:6]
    prefix = schedule_name_prefix(user_id)
    task_token = _slugify_schedule_token(task) or "reminder"
    room = MAX_SCHEDULE_NAME_LENGTH - len(prefix) - len(digest) - 1
    return f"{prefix}{task_token[:max(room, 1)]}-{digest}"[:MAX_SCHEDULE_NAME_LENGTH]


_EXPR_RE = re.compile(r"^(at|rate|cron)\((.+)\)$", re.IGNORECASE)


def is_valid_schedule_expression(expr: str) -> bool:
    """Cheap shape check: ``at(...)``, ``rate(...)`` or ``cron(...)`` only."""
    return bool(_EXPR_RE.match((expr or "").strip()))


def validate_schedule_expression(expr: str, *, now: datetime) -> Optional[str]:
    """Return an error message, or ``None`` when ``expr`` is usable.

    ``at(...)`` must be a local ``YYYY-MM-DDTHH:MM:SS`` strictly after ``now``
    (an aware datetime in the user's timezone).
    """
    value = (expr or "").strip()
    match = _EXPR_RE.match(value)
    if not match:
        return "Use at(YYYY-MM-DDTHH:MM:SS), cron(...) or rate(...)."
    kind, inner = match.group(1).lower(), match.group(2).strip()
    if kind == "at":
        try:
            when = datetime.strptime(inner, _AT_FORMAT).replace(tzinfo=now.tzinfo)
        except ValueError:
            return "at() needs a local time formatted YYYY-MM-DDTHH:MM:SS."
        if when <= now:
            return "That time is in the past; pick a future time."
    elif kind == "cron" and len(inner.split()) != 6:
        return "cron() needs six fields: minutes hours day-of-month month day-of-week year."
    return None


def build_create_schedule_kwargs(
    *,
    user_id: str,
    schedule_expression: str,
    task: str,
    group_name: str,
    invoker_arn: str,
    role_arn: str,
    timezone_name: str = DEFAULT_TIMEZONE,
) -> dict[str, Any]:
    """Build the ``scheduler.create_schedule`` kwargs for a reminder (pure).

    The target ``Input`` is ``{"user_ids": [user_id], "task_type": task}``,
    matching the cron Lambda's event contract.
    """
    payload = {"user_ids": [user_id], "task_type": task}
    return {
        "Name": derive_schedule_name(user_id, task, schedule_expression),
        "GroupName": group_name,
        "ScheduleExpression": schedule_expression,
        "ScheduleExpressionTimezone": timezone_name,
        "FlexibleTimeWindow": {"Mode": "OFF"},
        # Fired one-off at(...) schedules never auto-delete otherwise.
        "ActionAfterCompletion": "DELETE",
        "Target": {"Arn": invoker_arn, "RoleArn": role_arn, "Input": json.dumps(payload)},
    }


def task_from_schedule_name(user_id: str, name: str) -> str:
    """Recover the task label from a schedule name (best effort)."""
    rest = name[len(schedule_name_prefix(user_id)) :]
    return rest.rsplit("-", 1)[0] if "-" in rest else rest


# =============================================================================
# Cron-fire prompt and response (pure)
# =============================================================================
def build_cron_nudge_prompt(task_type: str) -> str:
    """Build the user-turn instruction for a scheduled fire.

    An explicit reminder (any task other than :data:`SWEEP_TASK_TYPE`) must
    always be delivered. A sweep may reply :data:`NOTHING_DUE_SENTINEL`.
    """
    label = (task_type or SWEEP_TASK_TYPE).strip() or SWEEP_TASK_TYPE
    if label == SWEEP_TASK_TYPE:
        return (
            "This is an automated proactive check: the user did not just message "
            "you. Using only what you remember about the user (above), decide "
            "whether anything is due right now. If something is, write one short, "
            "friendly message about it (no preamble, under 400 characters). If "
            f"nothing is due, reply with exactly {NOTHING_DUE_SENTINEL} and "
            "nothing else."
        )
    human_label = label.replace("_", " ").strip()
    return (
        f'This is a reminder you promised the user about: "{human_label}". It is '
        "now time to send it: the user did not just message you. Write one "
        "short, friendly reminder (no preamble, under 400 characters), "
        "personalized with whatever you remember about them (above). Always "
        f"write the reminder: do NOT reply {NOTHING_DUE_SENTINEL}, even if you "
        "have no stored context about this task."
    )


def interpret_cron_response(text: str) -> str:
    """Map a cron response to deliverable text, or ``""`` when nothing to send."""
    stripped = (text or "").strip()
    if not stripped:
        return ""
    if stripped.strip(".!\"' ").upper() == NOTHING_DUE_SENTINEL:
        return ""
    return stripped


# =============================================================================
# Intent gates (pure)
# =============================================================================
# Reminders and memory edits are only allowed when the USER asked for them in
# their own recent messages, never on the model's or a tool result's say-so.
_SCHEDULING_INTENT_KEYWORDS = (
    "remind", "reminder", "schedule", "every day", "every morning", "every night",
    "every week", "each day", "each week", "daily", "weekly", "nightly",
    "recurring", "wake me", "nudge", "notify", "alert me", "ping me",
    "minutes from now", "hours from now", "in a few minutes", "cancel",
)


def has_scheduling_intent(text: str) -> bool:
    """Whether the user's text asks to create, list or cancel a reminder."""
    lowered = (text or "").lower()
    return any(keyword in lowered for keyword in _SCHEDULING_INTENT_KEYWORDS)


# =============================================================================
# Scheduler client
# =============================================================================
@dataclass(frozen=True)
class Reminder:
    """One of the user's reminder schedules."""

    name: str
    task: str
    expression: str
    timezone: str


class ReminderScheduler:
    """Creates, lists and deletes one user's reminders in the reminder group."""

    def __init__(
        self,
        *,
        group_name: str,
        invoker_arn: str,
        role_arn: str,
        timezone_name: str = DEFAULT_TIMEZONE,
        client: Optional[Any] = None,
    ) -> None:
        self._group_name = group_name
        self._invoker_arn = invoker_arn
        self._role_arn = role_arn
        self.timezone_name = timezone_name
        self._client = client

    @classmethod
    def from_env(cls, timezone_name: str = DEFAULT_TIMEZONE) -> Optional["ReminderScheduler"]:
        """Build from the injected env vars, or ``None`` when any is unset."""
        group_name = os.environ.get(CRON_SCHEDULER_GROUP_ENV, "")
        invoker_arn = os.environ.get(CRON_INVOKER_FUNCTION_ARN_ENV, "")
        role_arn = os.environ.get(CRON_SCHEDULER_ROLE_ARN_ENV, "")
        if not (group_name and invoker_arn and role_arn):
            return None
        return cls(
            group_name=group_name,
            invoker_arn=invoker_arn,
            role_arn=role_arn,
            timezone_name=timezone_name,
        )

    @property
    def tzinfo(self) -> ZoneInfo:
        return ZoneInfo(self.timezone_name)

    def _scheduler_client(self) -> Any:
        if self._client is None:
            import boto3

            self._client = boto3.client("scheduler")
        return self._client

    def build_kwargs(self, *, user_id: str, schedule_expression: str, task: str) -> dict[str, Any]:
        """``create_schedule`` kwargs with this scheduler's config (pure)."""
        return build_create_schedule_kwargs(
            user_id=user_id,
            schedule_expression=schedule_expression,
            task=task,
            group_name=self._group_name,
            invoker_arn=self._invoker_arn,
            role_arn=self._role_arn,
            timezone_name=self.timezone_name,
        )

    def create_schedule(self, *, user_id: str, schedule_expression: str, task: str) -> bool:
        """Create a reminder; ``False`` (logged) on failure, never raises."""
        kwargs = self.build_kwargs(user_id=user_id, schedule_expression=schedule_expression, task=task)
        try:
            self._scheduler_client().create_schedule(**kwargs)
            return True
        except Exception as exc:  # noqa: BLE001 — degrade gracefully.
            if type(exc).__name__ == "ConflictException":
                return True  # the identical reminder already exists
            logger.error("create_schedule failed (task=%s)", task, exc_info=True)
            return False

    def list_reminders(self, user_id: str) -> list[Reminder]:
        """The user's pending reminders (empty on error)."""
        client = self._scheduler_client()
        prefix = schedule_name_prefix(user_id)
        reminders: list[Reminder] = []
        try:
            token = None
            while True:
                kwargs: dict[str, Any] = {"GroupName": self._group_name, "NamePrefix": prefix}
                if token:
                    kwargs["NextToken"] = token
                page = client.list_schedules(**kwargs)
                for summary in page.get("Schedules", []):
                    detail = client.get_schedule(GroupName=self._group_name, Name=summary["Name"])
                    reminders.append(
                        Reminder(
                            name=summary["Name"],
                            task=task_from_schedule_name(user_id, summary["Name"]),
                            expression=detail.get("ScheduleExpression", ""),
                            timezone=detail.get("ScheduleExpressionTimezone", "UTC"),
                        )
                    )
                token = page.get("NextToken")
                if not token:
                    return reminders
        except Exception:  # noqa: BLE001
            logger.error("Listing reminders failed", exc_info=True)
            return reminders

    def delete_reminder(self, user_id: str, name: str) -> bool:
        """Delete one of this user's reminders; refuses other users' names."""
        if not name.startswith(schedule_name_prefix(user_id)):
            return False
        try:
            self._scheduler_client().delete_schedule(GroupName=self._group_name, Name=name)
            return True
        except Exception:  # noqa: BLE001
            logger.error("delete_schedule failed", exc_info=True)
            return False
