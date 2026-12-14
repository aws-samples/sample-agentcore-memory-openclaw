"""Reminders via EventBridge Scheduler.

When the agent agrees to a reminder, the runtime creates a schedule in a
dedicated group whose target is the Cron Lambda. When it fires, the Cron Lambda
re-invokes the runtime (``invocation_type="cron"``), which composes the reminder
text from memory and hands it to the outbound channel.

Two ways a reminder is recognized after a turn:

1. A ``[[SCHEDULE expr="..." task="..."]]`` directive in the reply (parsed and
   stripped before the user sees it).
2. A JSON-only extraction pass over the turn, gated on scheduling keywords, for
   when the model agreed in prose without emitting a directive.

Phase 2 replaces both with an explicit ``schedule_reminder`` tool; the
extraction pass stays as a fallback until the tool proves reliable.
"""

from __future__ import annotations

import json
import logging
import os
import re
from datetime import datetime, timezone
from typing import Any, Optional

from .config import (
    CRON_INVOKER_FUNCTION_ARN_ENV,
    CRON_SCHEDULER_GROUP_ENV,
    CRON_SCHEDULER_ROLE_ARN_ENV,
)

logger = logging.getLogger("gp_agent.scheduling")

MAX_SCHEDULE_NAME_LENGTH = 64
SCHEDULE_NAME_PREFIX = "gp"

# A generic proactive check (no specific requested task). It may yield nothing;
# any other task_type is an explicit reminder that must always deliver.
SWEEP_TASK_TYPE = "scheduled_check"
# Sentinel the model emits on a sweep when nothing is due; mapped to "".
NOTHING_DUE_SENTINEL = "NOTHING_DUE"


# =============================================================================
# Schedule construction (pure)
# =============================================================================
def _slugify_schedule_token(value: str) -> str:
    """Reduce a string to the Scheduler name charset ``[0-9a-zA-Z-_.]``."""
    return re.sub(r"[^0-9a-zA-Z._-]+", "-", (value or "").strip()).strip("-")


def derive_schedule_name(user_id: str, task: str) -> str:
    """Derive a deterministic schedule name, unique per user + task.

    Deterministic so re-requesting the same reminder targets the same schedule
    instead of creating a duplicate. Truncated to the 64-character limit.

    Args:
        user_id: The user the reminder belongs to.
        task: The task label.

    Returns:
        A name matching ``[0-9a-zA-Z-_.]{1,64}``.
    """
    user_token = _slugify_schedule_token(user_id) or "user"
    task_token = _slugify_schedule_token(task) or "reminder"
    return f"{SCHEDULE_NAME_PREFIX}-{user_token}-{task_token}"[:MAX_SCHEDULE_NAME_LENGTH]


def build_create_schedule_kwargs(
    *,
    user_id: str,
    schedule_expression: str,
    task: str,
    group_name: str,
    invoker_arn: str,
    role_arn: str,
    description: Optional[str] = None,
) -> dict[str, Any]:
    """Build the ``scheduler.create_schedule`` kwargs for a reminder (pure).

    The target ``Input`` is ``{"user_ids": [user_id], "task_type": task}``,
    matching the Cron Lambda's event contract.

    Args:
        user_id: The user to remind.
        schedule_expression: ``at(...)``, ``rate(...)`` or ``cron(...)``.
        task: The task label (becomes ``task_type``).
        group_name: The reminder schedule group.
        invoker_arn: The Cron Lambda ARN.
        role_arn: The role EventBridge Scheduler assumes to invoke it.
        description: Optional description.

    Returns:
        Kwargs for ``create_schedule``.
    """
    payload = {"user_ids": [user_id], "task_type": task}
    kwargs: dict[str, Any] = {
        "Name": derive_schedule_name(user_id, task),
        "GroupName": group_name,
        "ScheduleExpression": schedule_expression,
        "FlexibleTimeWindow": {"Mode": "OFF"},
        # Fired one-off at(...) schedules never auto-delete otherwise.
        "ActionAfterCompletion": "DELETE",
        "Target": {"Arn": invoker_arn, "RoleArn": role_arn, "Input": json.dumps(payload)},
    }
    if description:
        kwargs["Description"] = description
    return kwargs


# =============================================================================
# Cron-fire prompt and response (pure)
# =============================================================================
def build_cron_nudge_prompt(task_type: str) -> str:
    """Build the user-turn instruction for a scheduled fire.

    An explicit reminder (any task other than :data:`SWEEP_TASK_TYPE`) must
    always be delivered. A sweep may reply :data:`NOTHING_DUE_SENTINEL`.

    Args:
        task_type: The scheduled task label.

    Returns:
        The instruction used as the user message for the cron turn.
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
    """Map a cron response to deliverable text, or ``""`` when nothing to send.

    Args:
        text: The raw model response.

    Returns:
        The reminder text, or ``""``.
    """
    stripped = (text or "").strip()
    if not stripped:
        return ""
    if stripped.strip(".!\"' ").upper() == NOTHING_DUE_SENTINEL:
        return ""
    return stripped


# =============================================================================
# [[SCHEDULE ...]] directives (pure)
# =============================================================================
_SCHEDULE_TAG_RE = re.compile(r"\[\[SCHEDULE\b[^\]]*?\]\]", re.IGNORECASE | re.DOTALL)
_SCHEDULE_EXPR_RE = re.compile(r'expr\s*=\s*"([^"]*)"', re.IGNORECASE)
_SCHEDULE_TASK_RE = re.compile(r'task\s*=\s*"([^"]*)"', re.IGNORECASE)
_SCHEDULE_EXPR_PREFIXES = ("at(", "rate(", "cron(")


def is_valid_schedule_expression(expr: str) -> bool:
    """Cheap pre-filter: ``at(...)``, ``rate(...)`` or ``cron(...)`` only."""
    value = (expr or "").strip()
    return value.endswith(")") and value.lower().startswith(_SCHEDULE_EXPR_PREFIXES)


def parse_schedule_directives(text: str) -> tuple[str, list[dict[str, str]]]:
    """Extract ``[[SCHEDULE ...]]`` directives and strip them from the reply.

    Invalid tags are stripped but not returned. ``task`` defaults to
    ``"reminder"``.

    Args:
        text: The raw reply.

    Returns:
        ``(cleaned_text, directives)``.
    """
    if not text:
        return "", []
    directives: list[dict[str, str]] = []
    for tag in _SCHEDULE_TAG_RE.findall(text):
        expr_match = _SCHEDULE_EXPR_RE.search(tag)
        if not expr_match:
            continue
        expr = expr_match.group(1).strip()
        if not is_valid_schedule_expression(expr):
            continue
        task_match = _SCHEDULE_TASK_RE.search(tag)
        task = (task_match.group(1).strip() if task_match else "") or "reminder"
        directives.append({"expr": expr, "task": task})
    cleaned = _SCHEDULE_TAG_RE.sub("", text)
    # Drop code spans/fences the model wrapped around a tag, now left empty.
    cleaned = re.sub(r"(?m)^[ \t]*`{1,3}[ \t]*`{0,3}[ \t]*$", "", cleaned)
    cleaned = re.sub(r"[ \t]+\n", "\n", cleaned)
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned).strip()
    return cleaned, directives


# =============================================================================
# Extraction second pass (pure parts)
# =============================================================================
_SCHEDULING_INTENT_KEYWORDS = (
    "remind",
    "reminder",
    "schedule",
    "every day",
    "every morning",
    "every week",
    "each day",
    "each week",
    "daily",
    "weekly",
    "nightly",
    "recurring",
    "wake me",
    "nudge",
    "notify",
    "alert me",
    "ping me",
    "in a few minutes",
    "minutes from now",
    "hours from now",
    "tomorrow",
    "next week",
    "at 9",
    "o'clock",
)


def has_scheduling_intent(text: str) -> bool:
    """Keyword gate for the extraction pass (errs toward recall)."""
    lowered = (text or "").lower()
    return any(keyword in lowered for keyword in _SCHEDULING_INTENT_KEYWORDS)


SCHEDULE_EXTRACTION_SYSTEM_PROMPT = (
    "You are a precise scheduling extractor. You are given a user's message and "
    "the assistant's reply to it. Your ONLY job is to output the reminders the "
    "assistant actually agreed to set, as strict JSON: no prose, no markdown, no "
    "code fences. Output exactly one JSON object of the form "
    '{"schedules": [{"expr": "<expression>", "task": "<short_label>"}]}. '
    "Rules: (1) Include a reminder ONLY when the assistant clearly confirmed it "
    "would remind the user; if it is still asking a question or has not "
    'committed, output {"schedules": []}. '
    "(2) expr MUST be a valid Amazon EventBridge Scheduler expression, all times "
    "in UTC, computed from the provided current UTC time. "
    "(3) If the reminder RECURS ('every', 'daily', 'each morning', 'weekly', "
    "etc.) you MUST use a recurring expression: "
    "cron(minutes hours day-of-month month day-of-week year) or "
    "rate(<n> <minutes|hours|days>), NEVER a one-off at(). Convert the stated "
    "local time to UTC. "
    "(4) Use one-off at(YYYY-MM-DDTHH:MM:SS) ONLY for a single non-recurring "
    "reminder, strictly in the FUTURE relative to the current UTC time; if the "
    "stated clock time already passed today, roll it to the next day. Prefer the "
    "exact absolute time the assistant already stated. "
    "(5) task is a short snake_case label (e.g. call_mom, pay_rent). "
    "(6) Output ONLY the JSON object."
)


def _at_expression_is_future(expr: str, now: datetime) -> bool:
    """``True`` for rate/cron, or an ``at(...)`` strictly after ``now``."""
    value = (expr or "").strip()
    if not value.lower().startswith("at("):
        return True
    inner = value[value.find("(") + 1 : value.rfind(")")].strip()
    try:
        when = datetime.strptime(inner, "%Y-%m-%dT%H:%M:%S").replace(tzinfo=timezone.utc)
    except ValueError:
        return False
    return when > now


def build_schedule_extraction_user_prompt(
    *, user_message: str, assistant_reply: str, now_iso: str
) -> str:
    """Build the user turn for the extraction pass."""
    return (
        f"Current UTC time: {now_iso}\n\n"
        f"User message:\n{user_message}\n\n"
        f"Assistant reply:\n{assistant_reply}\n\n"
        "Extract the reminders the assistant agreed to set as JSON now."
    )


def parse_extracted_schedules(raw: str, *, now: Optional[datetime] = None) -> list[dict[str, str]]:
    """Parse the extraction JSON into validated directives (never raises).

    Args:
        raw: The raw extraction output (may be wrapped in prose).
        now: When given, past one-off ``at(...)`` entries are dropped.

    Returns:
        ``[{"expr", "task"}]`` (possibly empty).
    """
    text = (raw or "").strip()
    start, end = text.find("{"), text.rfind("}")
    if start == -1 or end == -1 or end < start:
        return []
    try:
        data = json.loads(text[start : end + 1])
    except (ValueError, TypeError):
        return []
    raw_schedules = data.get("schedules") if isinstance(data, dict) else None
    if not isinstance(raw_schedules, list):
        return []
    directives: list[dict[str, str]] = []
    for entry in raw_schedules:
        if not isinstance(entry, dict):
            continue
        expr = str(entry.get("expr", "")).strip()
        if not is_valid_schedule_expression(expr):
            continue
        if now is not None and not _at_expression_is_future(expr, now):
            logger.warning("Dropping past/invalid one-off schedule expr: %s", expr)
            continue
        task = str(entry.get("task", "")).strip() or "reminder"
        directives.append({"expr": expr, "task": task})
    return directives


# =============================================================================
# Scheduler client
# =============================================================================
class ReminderScheduler:
    """Creates reminder schedules in the dedicated EventBridge Scheduler group."""

    def __init__(
        self,
        *,
        group_name: str,
        invoker_arn: str,
        role_arn: str,
        client: Optional[Any] = None,
    ) -> None:
        self._group_name = group_name
        self._invoker_arn = invoker_arn
        self._role_arn = role_arn
        self._client = client

    @classmethod
    def from_env(cls) -> Optional["ReminderScheduler"]:
        """Build from the injected env vars, or ``None`` when any is unset."""
        group_name = os.environ.get(CRON_SCHEDULER_GROUP_ENV, "")
        invoker_arn = os.environ.get(CRON_INVOKER_FUNCTION_ARN_ENV, "")
        role_arn = os.environ.get(CRON_SCHEDULER_ROLE_ARN_ENV, "")
        if not (group_name and invoker_arn and role_arn):
            return None
        return cls(group_name=group_name, invoker_arn=invoker_arn, role_arn=role_arn)

    def _scheduler_client(self) -> Any:
        if self._client is None:
            import boto3

            self._client = boto3.client("scheduler")
        return self._client

    def build_kwargs(
        self,
        *,
        user_id: str,
        schedule_expression: str,
        task: str,
        description: Optional[str] = None,
    ) -> dict[str, Any]:
        """Build ``create_schedule`` kwargs with this scheduler's config (pure)."""
        return build_create_schedule_kwargs(
            user_id=user_id,
            schedule_expression=schedule_expression,
            task=task,
            group_name=self._group_name,
            invoker_arn=self._invoker_arn,
            role_arn=self._role_arn,
            description=description,
        )

    def create_schedule(
        self,
        *,
        user_id: str,
        schedule_expression: str,
        task: str,
        description: Optional[str] = None,
    ) -> bool:
        """Create a reminder; ``False`` (logged) on failure, never raises."""
        kwargs = self.build_kwargs(
            user_id=user_id,
            schedule_expression=schedule_expression,
            task=task,
            description=description,
        )
        try:
            self._scheduler_client().create_schedule(**kwargs)
            return True
        except Exception:  # noqa: BLE001 — degrade gracefully.
            logger.error(
                "create_schedule failed (task=%s, expr=%s)",
                task,
                schedule_expression,
                exc_info=True,
            )
            return False
