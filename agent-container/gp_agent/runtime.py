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

Per turn: validate the user, apply any persona-mode command, retrieve
memories, load the session's recent history, run the Strands agent with this
turn's tools, persist the user's message and the reply.

Phase 4 adds Presidio redaction of the inbound message and of the reply before
``CreateEvent``.
"""

from __future__ import annotations

import logging
import re
import uuid
from datetime import datetime
from typing import Any, Optional, Protocol
from zoneinfo import ZoneInfo

from .config import CRON_INVOCATION_TYPE, DEFAULT_TIMEZONE, HISTORY_TURNS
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
from .scheduling import ReminderScheduler, build_cron_nudge_prompt, interpret_cron_response
from .tools import Permissions, TurnContext, build_tools
from gp_privacy.vault import Redaction, VaultClient, privacy_note, redact_and_store

logger = logging.getLogger("gp_agent.runtime")

DEFAULT_SEARCH_QUERY = "the user's preferences, people, routines and ongoing plans"


class Agent(Protocol):
    """The model adapter the runtime drives (see :mod:`gp_agent.bedrock`)."""

    def chat(
        self,
        *,
        system_prompt: str,
        history: list[dict[str, Any]],
        message: str,
        images: Optional[list[dict[str, Any]]] = None,
        tools: Optional[list[Any]] = None,
    ) -> str: ...

    def compose_reminder(self, *, system_prompt: str, message: str) -> str: ...


def error_envelope(error: str, message: str) -> dict[str, Any]:
    """Build a non-raising error envelope (no user content in ``message``)."""
    return {"ok": False, "error": error, "message": message}


def now_hint(now: datetime) -> str:
    """Context appended to the user turn (not the cached system prompt, not
    persisted) so the model knows the user's local date and time."""
    return (
        f"\n\n[Context: it is now {now:%A, %B %-d, %Y, %-I:%M %p} {now.tzname()} "
        f"(timezone {now.tzinfo}). Reminder times are in this timezone.]"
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
        timezone_name: str = DEFAULT_TIMEZONE,
        history_turns: int = HISTORY_TURNS,
        vault: Optional[VaultClient] = None,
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
        self._tz = ZoneInfo(timezone_name)
        self._history_turns = history_turns
        self._vault = vault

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

        # Privacy first: sensitive values go to the vault and are replaced with
        # placeholders before the message is used for anything (retrieval,
        # the model, memory, logs). The relay already does this; this is the
        # backstop for every other path.
        message, redactions = redact_and_store(str(payload.get("message", "")), user_id, self._vault)
        redactions = _relay_redactions(payload) + redactions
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

        now = datetime.now(self._tz)
        ctx: Optional[TurnContext] = None
        try:
            if is_cron:
                response_text = self._agent.compose_reminder(
                    system_prompt=system_prompt,
                    message=build_cron_nudge_prompt(task_type) + now_hint(now),
                )
            else:
                ctx = TurnContext(
                    user_id=user_id,
                    now=now,
                    permissions=Permissions.from_user_message(message),
                    memory=self._memory,
                    scheduler=self._scheduler,
                    search=lambda query: self._memory.retrieve(user_id, query),
                    vault=self._vault,
                )
                history = self._memory.recent_turns(user_id, session_id, self._history_turns)
                response_text = self._agent.chat(
                    system_prompt=system_prompt,
                    history=history,
                    message=message + mode_note + privacy_note(redactions) + now_hint(now),
                    images=images,
                    tools=build_tools(ctx),
                )
        except Exception:  # noqa: BLE001
            logger.exception("Agent failed to process the invocation")
            return error_envelope("AGENT_ERROR", "The assistant failed to process the request.")

        if is_cron:
            # Synthetic cron turns are never persisted, so they can't pollute
            # long-term memory extraction.
            text, _ = redact_and_store(interpret_cron_response(response_text), user_id, self._vault)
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

        if ctx and ctx.actions:
            logger.info("Tool actions this turn: %s", ",".join(ctx.actions))
        # Backstop on the reply too (e.g. the model read a number off a photo).
        response_text, reply_redactions = redact_and_store(response_text, user_id, self._vault)

        # Not persisted: a mode-switch turn (so extraction never stores "Andy
        # was upgraded" as a fact) and a turn that deleted memories (so
        # extraction can't re-learn the fact from "forget that my sister...").
        forgot = bool(ctx and ctx.count("forget"))
        persisted = False
        if not mode_changed and not forgot:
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
                "schedules_created": ctx.count("schedule") if ctx else 0,
                "tool_actions": list(ctx.actions) if ctx else [],
                "persona_mode": mode.value,
                "redactions": len(redactions) + len(reply_redactions),
            },
        }


def _relay_redactions(payload: dict[str, Any]) -> list[Redaction]:
    """Redactions the relay already made (labels only, validated)."""
    out = []
    for item in payload.get("redactions") or []:
        if not isinstance(item, dict):
            continue
        label, kind = str(item.get("label", "")), str(item.get("kind", ""))
        if re.fullmatch(r"[a-z0-9_-]{1,40}", label) and re.fullmatch(r"[a-z_]{1,40}", kind):
            out.append(Redaction(label, kind, bool(item.get("stored"))))
    return out[:20]
