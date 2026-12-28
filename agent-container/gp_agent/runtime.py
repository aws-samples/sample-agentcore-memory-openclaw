"""Per-turn orchestration.

Invocation payload (built by the Signal relay or the cron Lambda)::

    {
      "user_id": "owner",            # internal id assigned by the channel
      "channel": "signal",           # informational
      "session_id": "...",           # conversation session
      "message": "...",
      "images": [{"data": <base64>, "media_type": "image/png"}],
      "invocation_type": "message" | "cron" | "approval",
      "task_type": "...",            # cron only
      "approval_id": "...",          # approval only, with
      "decision": "approve" | "cancel"
    }

Per turn: validate the user, apply any persona-mode command, retrieve
memories, load the session's recent history, run the Strands agent with this
turn's tools, persist the user's message and the reply.

Privacy: sensitive values are moved to the vault before anything else sees
the message (see ``gp_privacy``), and the reply is checked again before it is
saved or returned.

Approvals: a reply that shows an action to approve (an email) carries its id. When
the user reacts to that message with 👍 or 👎, the relay sends the id back, which
runs or cancels exactly what was shown, without the model.
"""

from __future__ import annotations

import logging
import re
import uuid
from datetime import date, datetime, timedelta
from typing import Any, Callable, Optional, Protocol
from zoneinfo import ZoneInfo

from .config import CRON_INVOCATION_TYPE, DEFAULT_TIMEZONE, HISTORY_TURNS
from .identity import is_valid_user_id
from .memory import AgentMemory, assemble_memory_context, render_memory_context
from .page import links_in
from .persona import NEWS_PERSONA, build_system_prompt
from .persona_mode import (
    InMemoryModeStore,
    ModeStore,
    PersonaMode,
    detect_mode_command,
    mode_change_note,
)
from . import calendar_check, email_check, news, recap
from .scheduling import ReminderScheduler, build_cron_nudge_prompt, interpret_cron_response
from .google import OutgoingEmail
from .tools import APPROVE, Permissions, TurnContext, build_tools
from gp_privacy.vault import Redaction, VaultClient, privacy_note, redact_and_store

logger = logging.getLogger("gp_agent.runtime")

NOTHING_PREPARED = "⚠️ I didn't manage to prepare that, so there's nothing to approve yet. Please ask me again."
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
        google: Any = None,
        state: Any = None,
        news_store: Any = None,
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
        self._google = google
        self._state = state
        self._news = news_store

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

        if payload.get("invocation_type") == "approval":
            return self._handle_approval(user_id, payload.get("approval_id"), payload.get("decision"))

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

        if not is_cron and self._state is not None and self._news is not None:
            recap.note_seen(self._state, user_id, datetime.now(self._tz).date())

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

        if is_cron and task_type == calendar_check.TASK_TYPE:
            return self._check_calendar(user_id, mode)
        if is_cron and task_type == email_check.TASK_TYPE:
            return self._check_email(user_id, mode)
        if is_cron and task_type == news.TASK_TYPE:
            return self._news_digest(user_id, mode)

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
                    google=self._google,
                    state=self._state,
                    news=self._news,
                    write=self._writer(now),
                )
                history = self._memory.recent_turns(user_id, session_id, self._history_turns)
                # Links the user sent, not those in Andy's replies: he could have made one up.
                ctx.links = links_in("\n".join([message, *(
                    block.get("text", "") for m in history if m["role"] == "user" for block in m["content"])]))
                response_text = self._agent.chat(
                    system_prompt=system_prompt,
                    history=history,
                    message=message + mode_note + privacy_note(redactions) + now_hint(now),
                    images=images,
                    tools=build_tools(ctx),
                )
                if APPROVE in response_text and not ctx.approval:
                    logger.warning("The reply imitated a message to approve")
                    response_text = NOTHING_PREPARED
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
        # Notices (sign-in links, the email awaiting 👍) come from the tools, not
        # the model, so it can't alter or hide them. The relay sends each as its
        # own plain-text message (no styling that could hide characters).
        notices = list(ctx.notices) if ctx else []
        untrusted_turn = bool(ctx and ctx.untrusted)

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
                    *({"role": "TOOL", "content": notice} for notice in notices),
                    {"role": "ASSISTANT", "content": response_text.strip()},
                ],
                extract=not untrusted_turn,
            )

        return {
            "ok": True,
            "text": response_text,
            "notices": notices,
            **({"approval": ctx.approval} if ctx and ctx.approval else {}),
            "metadata": {
                "model_id": self._model_id,
                "memory_records_retrieved": len(assembled),
                "session_id": session_id,
                "transcript_persisted": persisted,
                "schedules_created": ctx.count("schedule") if ctx else 0,
                "tool_actions": list(ctx.actions) if ctx else [],
                "persona_mode": mode.value,
                "redactions": len(redactions) + len(reply_redactions),
                "untrusted_content": untrusted_turn,
            },
        }

    def _check_calendar(self, user_id: str, mode: PersonaMode) -> dict[str, Any]:
        """The morning calendar check (see :mod:`gp_agent.calendar_check`)."""
        from .google import GoogleApi, NotConnected

        if self._google is None or self._state is None:
            return self._daily_result(calendar_check.TASK_TYPE, "")
        now = datetime.now(self._tz)
        today = now.date().isoformat()
        try:
            record = self._state.get_daily("calcheck", user_id)
            if record["date"] == today:
                # A retry (the first try's message may not have been queued).
                return self._daily_result(calendar_check.TASK_TYPE, record["text"])
            mentioned = {k: d for k, d in record["mentioned"].items()
                         if (now.date() - date.fromisoformat(d)).days < 45}
            text = ""
            try:
                events = GoogleApi(self._google.access_token(user_id)).calendar_events(
                    *calendar_check.window(now), limit=250)
            except (NotConnected, PermissionError):
                last = mentioned.get(calendar_check.SIGN_IN_AGAIN)
                if not last or (now.date() - date.fromisoformat(last)).days >= calendar_check.SIGN_IN_GAP_DAYS:
                    mentioned[calendar_check.SIGN_IN_AGAIN] = today
                    text = calendar_check.SIGN_IN_MESSAGE
            else:
                found = calendar_check.candidates(events, mentioned, now)
                if found:
                    query = "; ".join(c.title for c in found)[:500]
                    memories = assemble_memory_context(self._memory.retrieve(user_id, query))
                    reply = self._agent.compose_reminder(
                        system_prompt=build_system_prompt(self._personas[mode], render_memory_context(memories)),
                        message=calendar_check.build_prompt(found) + now_hint(now),
                    )
                    picks = calendar_check.parse_reply(reply, found)
                    mentioned.update({c.key: today for c, _ in picks})
                    text, _ = redact_and_store("\n\n".join(m for _, m in picks), user_id, self._vault)
                logger.info("Calendar check: events=%d considered=%d", len(events), len(found))
            self._state.put_daily("calcheck", user_id, {"mentioned": mentioned, "date": today, "text": text})
        except Exception:  # noqa: BLE001
            logger.exception("Calendar check failed")
            return error_envelope("AGENT_ERROR", "The calendar check failed.")
        if text:
            self._save_daily_message(user_id, now, "calendar check", text)
        return self._daily_result(calendar_check.TASK_TYPE, text)

    def _check_email(self, user_id: str, mode: PersonaMode) -> dict[str, Any]:
        """The morning email check (see :mod:`gp_agent.email_check`)."""
        from .google import GoogleApi, NotConnected

        if self._google is None or self._state is None:
            return self._daily_result(email_check.TASK_TYPE, "")
        now = datetime.now(self._tz)
        today = now.date().isoformat()
        try:
            record = self._state.get_daily("mailcheck", user_id)
            if record["date"] == today:  # a retry
                return self._daily_result(email_check.TASK_TYPE, record["text"])
            mentioned = {k: d for k, d in record["mentioned"].items()
                         if (now.date() - date.fromisoformat(d)).days < 45}
            try:
                threads = GoogleApi(self._google.access_token(user_id)).gmail_threads(
                    email_check.QUERIES, email_check.THREADS_PER_QUERY)
            except (NotConnected, PermissionError):  # the calendar check says so
                return self._daily_result(email_check.TASK_TYPE, "")
            text = ""
            found = email_check.candidates(threads, mentioned, now)
            if found:
                ask = self._writer(now, self._personas[mode])
                picks = email_check.parse_reply(ask(email_check.build_prompt(found)), found)
                mentioned.update({c.key: today for c, _ in picks})
                text, _ = redact_and_store("\n\n".join(m for _, m in picks), user_id, self._vault)
            logger.info("Email check: threads=%d considered=%d", len(threads), len(found))
            self._state.put_daily("mailcheck", user_id, {"mentioned": mentioned, "date": today, "text": text})
        except Exception:  # noqa: BLE001
            logger.exception("Email check failed")
            return error_envelope("AGENT_ERROR", "The email check failed.")
        if text:
            self._save_daily_message(user_id, now, "email check", text)
        return self._daily_result(email_check.TASK_TYPE, text)

    def _news_digest(self, user_id: str, mode: PersonaMode) -> dict[str, Any]:
        """The morning news digest (see :mod:`gp_agent.news`)."""
        if self._news is None or self._state is None:
            return self._daily_result(news.TASK_TYPE, "")
        now = datetime.now(self._tz)
        today = now.date().isoformat()
        try:
            settings = self._news.get(user_id)
            if not settings.enabled:
                return self._daily_result(news.TASK_TYPE, "")
            record = self._state.get_daily("news", user_id)
            if record["date"] == today:  # a retry
                return self._daily_result(news.TASK_TYPE, record["text"])
            sent = {link: d for link, d in record["mentioned"].items()
                    if (now.date() - date.fromisoformat(d)).days < news.KEEP_DAYS}
            told, offered = record.get("told", []), record.get("offered", "")
            text = ""
            if settings.topics:
                ask = self._writer(now)
                items, unread = news.fetch_all(settings.topics, now)
                items = [i for i in items if i.link not in sent]
                stories = news.find_stories(items, settings.topics, told,
                                            self._writer(now, self._personas[mode]))
                recap.archive_day(self._state, user_id, now.date(), stories, settings.topics)
                days = []
                if settings.recap_day == recap.WEEKDAYS[now.weekday()]:
                    days = recap.read_days(self._state, user_id, now.date() - timedelta(days=recap.WEEK_DAYS - 1),
                                           now.date())
                if len({t.day for t in days}) > 1:
                    message, shown = recap.week(days, now.date(), settings.topics, ask)
                else:
                    sections = news.build_sections(stories, settings.topics)
                    shown = [s for section in sections for s in section.stories + section.also]
                    message = news.format_digest(sections, news.write_paragraphs(sections, ask), unread)
                    line, offered = recap.offer(self._state, user_id, now.date(), offered)
                    message += f"\n\n{line}" if line else ""
                sent.update({i.link: today for s in shown for i in s.items})
                told = ([s.label for s in shown] + told)[:news.MAX_TOLD]
                text, _ = redact_and_store(message, user_id, self._vault)
                logger.info("News digest: items=%d stories=%d", len(items), len(shown))
            self._state.put_daily("news", user_id, {"mentioned": sent, "told": told, "date": today, "text": text,
                                                   "offered": offered})
        except Exception:  # noqa: BLE001
            logger.exception("News digest failed")
            return error_envelope("AGENT_ERROR", "The news digest failed.")
        if text:
            self._save_daily_message(user_id, now, "news digest", text)
        return self._daily_result(news.TASK_TYPE, text)

    def _writer(self, now: datetime, persona: str = NEWS_PERSONA) -> Callable[[str], str]:
        """One model call without tools or memories, for the news and the email check."""
        return lambda prompt: self._agent.compose_reminder(system_prompt=persona, message=prompt + now_hint(now))

    def _save_daily_message(self, user_id: str, now: datetime, what: str, text: str) -> None:
        # History only (never extracted): lets the user answer the message.
        self._memory.persist(
            user_id, calendar_check.day_session_id(user_id, now),
            [{"role": "USER", "content": f"[Automated morning {what}, not written by the user]"},
             {"role": "ASSISTANT", "content": text}],
            extract=False,
        )

    def _daily_result(self, task_type: str, text: str) -> dict[str, Any]:
        return {"ok": True, "text": text,
                "metadata": {"model_id": self._model_id, "invocation_type": CRON_INVOCATION_TYPE,
                             "task_type": task_type, "delivered": bool(text),
                             "transcript_persisted": bool(text)}}

    def _handle_approval(self, user_id: str, approval_id: Any, decision: Any) -> dict[str, Any]:
        """Run or cancel the action that the user reacted to."""
        if (self._state is None or decision not in ("approve", "cancel")
                or not re.fullmatch(r"[0-9a-f]{24}", str(approval_id))):
            return error_envelope("INVALID_APPROVAL", "A valid approval_id and decision are required.")
        pending = self._state.take_pending(user_id, approval_id)
        if pending is None:
            return {"ok": True, "text": "That one is no longer waiting: it was already answered, or its hour is up. "
                                        "Ask me again if you still want it.",
                    "metadata": {"model_id": None, "transcript_persisted": False, "tool_actions": []}}
        if decision == "cancel":
            text = f"❌ Cancelled. Nothing was {'changed' if pending['kind'] == 'calendar_change' else 'sent'}."
        elif pending["kind"] == "gmail_send" and self._google is not None:
            text = self._send_email(user_id, OutgoingEmail.from_dict(pending["data"]))
        elif pending["kind"] == "calendar_change" and self._google is not None:
            text = self._change_event(user_id, pending["data"])
        else:
            text = "That action can't be run any more."
        logger.info("Approval %s for %s", decision, pending["kind"])
        return {"ok": True, "text": text,
                "metadata": {"model_id": None, "transcript_persisted": False,
                             "tool_actions": [f"{pending['kind']}_{decision}"]}}

    def _send_email(self, user_id: str, email: OutgoingEmail) -> str:
        from .google import GoogleApi, GoogleError, NoAnswer, NotConnected

        try:
            GoogleApi(self._google.access_token(user_id)).gmail_send(email)
        except NotConnected:
            return "⚠️ Not sent: Google access has expired. Ask Andy again after reconnecting."
        except NoAnswer:
            return ("⚠️ Gmail didn't answer, so this may or may not have been sent. "
                    "Check your Sent folder before trying again.")
        except (GoogleError, PermissionError) as exc:
            return f"⚠️ Not sent: {exc}"
        except Exception:  # noqa: BLE001
            logger.exception("Sending the approved email failed")
            return "⚠️ Not sent: Gmail is unavailable right now. Ask me to prepare it again in a minute."
        return f"✅ Sent to {', '.join(email.to)}: “{email.subject}”."

    def _change_event(self, user_id: str, data: dict[str, Any]) -> str:
        from .google import GoogleApi, GoogleError, NoAnswer, NotConnected

        try:
            GoogleApi(self._google.access_token(user_id)).calendar_patch(data["event_id"], data["changes"])
        except NotConnected:
            return "⚠️ Not changed: Google access has expired. Ask Andy again after reconnecting."
        except NoAnswer:
            return "⚠️ Google didn't answer, so this may or may not have been changed. Check your calendar."
        except (GoogleError, PermissionError) as exc:
            return f"⚠️ Not changed: {exc}"
        except Exception:  # noqa: BLE001
            logger.exception("Changing the approved event failed")
            return "⚠️ Not changed: Calendar is unavailable right now. Ask me to prepare it again in a minute."
        return f"✅ Calendar updated: “{data['title']}”."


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
