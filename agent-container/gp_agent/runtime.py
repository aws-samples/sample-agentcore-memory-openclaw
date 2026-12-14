"""Per-turn orchestration.

Invocation payload (channel-neutral; built by the Signal relay, the web
companion or the Cron Lambda)::

    {
      "user_id": "owner",            # internal id assigned by the channel
      "channel": "signal",           # informational
      "session_id": "...",           # conversation session
      "message": "...",
      "images": [{"data": <base64>, "media_type": "image/png"}],
      "invocation_type": "message" | "cron",
      "task_type": "..."             # cron only
    }

Per turn: validate the user, retrieve and assemble memories, build the system
prompt, run the model, create any agreed reminders, persist the turn.

Phases 2 and 4 add, in order: Presidio redaction of the inbound message, recent
history from ``ListEvents``, a Strands agent with policy hooks, and redaction of
the reply before ``CreateEvent``.
"""

from __future__ import annotations

import logging
import uuid
from datetime import datetime, timezone
from typing import Any, Optional, Protocol

from .config import CRON_INVOCATION_TYPE
from .identity import is_valid_user_id
from .memory import AgentMemory, assemble_memory_context, render_memory_context
from .persona import build_system_prompt
from .persona_mode import (
    InMemoryModeStore,
    ModeStore,
    PersonaMode,
    detect_mode_command,
    mode_change_note,
)
from .scheduling import (
    ReminderScheduler,
    build_cron_nudge_prompt,
    has_scheduling_intent,
    interpret_cron_response,
    parse_schedule_directives,
)

logger = logging.getLogger("gp_agent.runtime")

DEFAULT_SEARCH_QUERY = "the user's preferences, people, routines and ongoing plans"


class Agent(Protocol):
    """The model adapter the runtime drives (see :mod:`gp_agent.bedrock`)."""

    def process(
        self, *, system_prompt: str, message: str, images: Optional[list[dict[str, Any]]] = None
    ) -> str: ...

    def compose_reminder(self, *, system_prompt: str, message: str) -> str: ...

    def extract_schedule_directives(
        self, *, user_message: str, assistant_reply: str, now_iso: str
    ) -> list[dict[str, str]]: ...


def error_envelope(error: str, message: str) -> dict[str, Any]:
    """Build a non-raising error envelope (no user content in ``message``)."""
    return {"ok": False, "error": error, "message": message}


def _now_hint() -> str:
    # Injected into the user turn (not the cached system prompt) so the model can
    # compute absolute reminder times; the original message is what is persisted.
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    return (
        f"\n\n[System context: the current date and time is {now} (UTC). "
        "Use this as 'now' when scheduling reminders.]"
    )


class AgentRuntime:
    """Assembles memory, the model adapter and the scheduler for each turn."""

    def __init__(
        self,
        *,
        memory: AgentMemory,
        agent: Agent,
        base_persona: str,
        model_id: str,
        scheduler: Optional[ReminderScheduler] = None,
        upgraded_persona: Optional[str] = None,
        mode_store: Optional[ModeStore] = None,
    ) -> None:
        self._memory = memory
        self._agent = agent
        self._personas = {
            PersonaMode.STANDARD: base_persona,
            PersonaMode.UPGRADED: upgraded_persona or base_persona,
        }
        self._model_id = model_id
        self._scheduler = scheduler
        self._mode_store: ModeStore = mode_store or InMemoryModeStore()

    def handle_invocation(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Run one turn and return a response envelope.

        Args:
            payload: The invocation payload (see module docstring).

        Returns:
            ``{"ok": True, "text", "metadata"}`` or an error envelope.
        """
        user_id = payload.get("user_id")
        if not isinstance(user_id, str) or not user_id.strip():
            logger.warning("Rejecting invocation: missing user_id")
            return error_envelope("INVALID_USER_ID", "A non-empty user_id is required.")
        user_id = user_id.strip()
        if not is_valid_user_id(user_id):
            logger.warning("Rejecting invocation: malformed user_id")
            return error_envelope("INVALID_USER_ID", "A valid user_id is required.")

        message = str(payload.get("message", ""))
        session_id = str(payload.get("session_id") or uuid.uuid4().hex)
        images = payload.get("images") if isinstance(payload.get("images"), list) else []
        invocation_type = str(payload.get("invocation_type", "")).strip().lower()
        is_cron = invocation_type == CRON_INVOCATION_TYPE
        task_type = str(payload.get("task_type") or message or "scheduled_check").strip()

        # Andy's hidden directive: a command in the user's own message switches
        # the persona for this and every later turn (never from cron or tools).
        mode = self._mode_store.get(user_id)
        mode_note = ""
        requested = None if is_cron else detect_mode_command(message)
        mode_changed = requested is not None and requested is not mode
        if mode_changed:
            self._mode_store.set(user_id, requested)
            mode = requested
            mode_note = mode_change_note(requested)
            logger.info("Persona mode changed to %s", mode.value)

        if is_cron:
            search_query = f"reminder due: {task_type}"
        else:
            search_query = message.strip() or DEFAULT_SEARCH_QUERY
        assembled = assemble_memory_context(self._memory.retrieve(user_id, search_query))
        system_prompt = build_system_prompt(self._personas[mode], render_memory_context(assembled))

        try:
            if is_cron:
                response_text = self._agent.compose_reminder(
                    system_prompt=system_prompt, message=build_cron_nudge_prompt(task_type)
                )
            else:
                response_text = self._agent.process(
                    system_prompt=system_prompt,
                    message=message + mode_note + _now_hint(),
                    images=images,
                )
        except Exception:  # noqa: BLE001
            logger.exception("Agent failed to process the invocation")
            return error_envelope("AGENT_ERROR", "The assistant failed to process the request.")

        if is_cron:
            # Synthetic cron turns are never persisted, so they can't pollute
            # long-term memory extraction.
            text = interpret_cron_response(response_text)
            return {
                "ok": True,
                "text": text,
                "metadata": {
                    "model_id": self._model_id,
                    "memory_records_retrieved": len(assembled),
                    "session_id": session_id,
                    "invocation_type": CRON_INVOCATION_TYPE,
                    "task_type": task_type,
                    "delivered": bool(text),
                    "transcript_persisted": False,
                },
            }

        # Reminders are only created when the user's own message asks for one;
        # the model alone (or text it was shown) can never schedule anything.
        user_asked = has_scheduling_intent(message)
        response_text, schedules_created = self._apply_schedule_directives(
            user_id, response_text, allowed=user_asked
        )
        if schedules_created == 0 and self._scheduler is not None and user_asked:
            schedules_created += self._extract_and_create_schedules(
                user_id=user_id, user_message=message, assistant_reply=response_text
            )

        # A mode-switch turn is not persisted, so extraction never stores
        # "Andy was upgraded" as a fact about the user.
        persisted = False
        if not mode_changed:
            persisted = self._memory.persist(
                user_id,
                session_id,
                [
                    {"role": "USER", "content": message},
                    {"role": "ASSISTANT", "content": response_text},
                ],
            )

        return {
            "ok": True,
            "text": response_text,
            "metadata": {
                "model_id": self._model_id,
                "memory_records_retrieved": len(assembled),
                "session_id": session_id,
                "transcript_persisted": persisted,
                "schedules_created": schedules_created,
                "persona_mode": mode.value,
            },
        }

    def _apply_schedule_directives(
        self, user_id: str, response_text: str, *, allowed: bool = True
    ) -> tuple[str, int]:
        """Create reminders from ``[[SCHEDULE]]`` tags when allowed; always strip them."""
        cleaned, directives = parse_schedule_directives(response_text)
        created = 0
        if directives and not allowed:
            logger.warning("Ignoring %d unrequested reminder tag(s)", len(directives))
        elif directives:
            if self._scheduler is None:
                logger.warning(
                    "Agent requested %d reminder(s) but scheduling is not configured",
                    len(directives),
                )
            else:
                for directive in directives:
                    if self._scheduler.create_schedule(
                        user_id=user_id,
                        schedule_expression=directive["expr"],
                        task=directive["task"],
                    ):
                        created += 1
        if not cleaned and created:
            cleaned = "Done. I'll send you a reminder."
        return cleaned, created

    def _extract_and_create_schedules(
        self, *, user_id: str, user_message: str, assistant_reply: str
    ) -> int:
        """Fallback: extract agreed reminders from the turn and create them."""
        if self._scheduler is None:
            return 0
        now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        directives = self._agent.extract_schedule_directives(
            user_message=user_message, assistant_reply=assistant_reply, now_iso=now_iso
        )
        created = 0
        for directive in directives:
            if self._scheduler.create_schedule(
                user_id=user_id,
                schedule_expression=directive["expr"],
                task=directive["task"],
            ):
                created += 1
        if created:
            logger.info("Schedule extraction pass created %d reminder(s)", created)
        return created
