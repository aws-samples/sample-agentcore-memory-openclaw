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
from datetime import date, datetime, timedelta
from typing import Any, Callable, Optional

from strands import tool

from gp_privacy.detect import find_sensitive

from .google import GoogleApi, GoogleError, NotConnected, OutgoingEmail, untrusted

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
# Memories never hold anything shaped like an SSN, card or long account number
# (those go to the vault; this is a backstop for numbers the detector missed).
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
    google: Any = None  # gp_agent.google.GoogleAuth
    state: Any = None  # gp_agent.state.StateStore
    actions: list[str] = field(default_factory=list)  # audit trail for metadata/logs
    # Set once the turn has read third-party content (email, calendar, Drive).
    untrusted: bool = False
    # Text appended verbatim to the reply by the runtime, not the model: sign-in
    # links and the exact email awaiting approval can't be mangled or hidden.
    notices: list[str] = field(default_factory=list)
    _google_token: Optional[str] = None
    _google_link_sent: bool = False  # one sign-in session per turn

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
        if ctx.untrusted:
            return (
                "Not allowed in a turn that read email, calendar or Drive content (it could "
                "plant false memories). Tell the user what you'd save and ask them to say "
                "'remember ...' in a new message."
            )
        if _SENSITIVE_NUMBER_RE.search(fact) or "⟦" in fact:
            return (
                "Refused: that looks like an ID, card or account number. Don't store it in "
                "memory; sensitive numbers belong in the vault."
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

    core = [schedule_reminder, list_reminders, cancel_reminder, remember, search_memories, forget_memory, vault_items]
    if ctx.google is None:
        return core
    return core + build_google_tools(ctx)


# ---------------------------------------------------------------------------
# Google (Gmail, Calendar, Drive)
# ---------------------------------------------------------------------------
CONNECT_NOTICE = (
    "🔗 To connect your Google account, open this link within 10 minutes and allow access. "
    "Tap it once, and finish in the same Safari/Chrome tab (not a private tab):\n{link}"
)


def _google_call(ctx: TurnContext, fn: Callable[[GoogleApi], str]) -> str:
    """Run ``fn`` with this turn's Google token, handling sign-in and errors."""
    not_connected = (
        "Google isn't connected (or access expired). A sign-in link has been added "
        "below your reply automatically; tell the user to open it, then ask again. "
        "Don't write the link yourself, and don't call other Google tools this turn."
    )
    if ctx._google_link_sent:
        return not_connected
    for attempt in (0, 1):
        try:
            if ctx._google_token is None:
                ctx._google_token = ctx.google.access_token(ctx.user_id, force=attempt == 1)
            return fn(GoogleApi(ctx._google_token))
        except NotConnected as exc:
            if not exc.link:
                return "Google sign-in isn't available right now."
            ctx.notices.append(CONNECT_NOTICE.format(link=exc.link))
            ctx._google_link_sent = True
            return not_connected
        except PermissionError:
            ctx._google_token = None  # revoked or expired: sign in again
            continue
        except GoogleError as exc:
            return str(exc)
        except Exception:  # noqa: BLE001
            logger.warning("Google call failed", exc_info=True)
            return "Google is unavailable right now."
    return "Google access was rejected; ask the user to try again."


def _unsafe_outgoing(*parts: str) -> Optional[str]:
    text = "\n".join(parts)
    if "⟦" in text:
        return "Refused: vault values can't be put in emails. Ask the user to add it themselves."
    if find_sensitive(text):
        return "Refused: that text contains an ID, card, account number or password."
    return None


def _local_dt(ctx: TurnContext, value: str) -> tuple[dict[str, str], bool]:
    """Parse local YYYY-MM-DD[THH:MM] into a Calendar time; bool = all-day."""
    value = value.strip().replace(" ", "T")
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
        date.fromisoformat(value)
        return {"date": value}, True
    parsed = datetime.fromisoformat(value[:16])
    return {"dateTime": parsed.strftime("%Y-%m-%dT%H:%M:00"), "timeZone": str(ctx.now.tzinfo)}, False


def build_google_tools(ctx: TurnContext) -> list[Any]:
    tz = ctx.now.tzinfo

    @tool
    def gmail_search(query: str, max_results: int = 10) -> str:
        """Search the user's Gmail. Returns sender, subject, date, a snippet and
        an id per message (use gmail_read for the full text).

        Args:
            query: Gmail search syntax, e.g. "is:unread newer_than:2d",
                "from:alice@example.com", "subject:invoice after:2026/12/01".
            max_results: 1-20.
        """
        def run(api: GoogleApi) -> str:
            ctx.untrusted = True
            rows = api.gmail_search(query.strip() or "in:inbox", max(1, min(int(max_results), 20)))
            ctx.actions.append("gmail_search")
            if not rows:
                return "No matching emails."
            text = "\n".join(
                f"- id={r['id']} {'[unread] ' if r['unread'] else ''}{r['date']} | from: {r['from']} | "
                f"subject: {r['subject']} | {r['snippet'][:200]}" for r in rows
            )
            return untrusted("gmail search results", text)
        return _google_call(ctx, run)

    @tool
    def gmail_read(message_id: str) -> str:
        """Read one email in full (headers, text, attachment names).

        Args:
            message_id: An id from gmail_search.
        """
        def run(api: GoogleApi) -> str:
            ctx.untrusted = True
            m = api.gmail_message(message_id)
            ctx.actions.append("gmail_read")
            text = (f"id={m['id']}\nFrom: {m['from']}\nTo: {m['to']}\n" + (f"Cc: {m['cc']}\n" if m["cc"] else "")
                    + f"Date: {m['date']}\nSubject: {m['subject']}\n"
                    + (f"Attachments: {', '.join(m['attachments'])}\n" if m["attachments"] else "")
                    + f"\n{m['body']}")
            return untrusted(f"email from {m['from']}", text)
        return _google_call(ctx, run)

    def _outgoing(api: GoogleApi, to: str, subject: str, body: str, cc: str, reply_to_message_id: str):
        reply_to = api.gmail_message(reply_to_message_id) if reply_to_message_id.strip() else None
        return OutgoingEmail.build(to, subject, body, cc, reply_to)

    @tool
    def gmail_draft(to: str, subject: str, body: str, cc: str = "", reply_to_message_id: str = "") -> str:
        """Save an email as a Gmail draft (nothing is sent). Prefer this unless
        the user clearly asked you to send.

        Args:
            to: Comma-separated recipient email addresses.
            subject: Subject line.
            body: Plain-text body, signed as the user (not as Andy).
            cc: Optional comma-separated addresses.
            reply_to_message_id: To reply in a thread, the id of the email
                being answered.
        """
        refused = _unsafe_outgoing(subject, body)
        if refused:
            return refused

        def run(api: GoogleApi) -> str:
            try:
                email = _outgoing(api, to, subject, body, cc, reply_to_message_id)
            except ValueError as exc:
                return str(exc)
            api.gmail_create_draft(email)
            ctx.actions.append("gmail_draft")
            ctx.notices.append(f"📝 Draft saved in Gmail: to {', '.join(email.to)}, “{email.subject}”.")
            return "Draft saved in Gmail."
        return _google_call(ctx, run)

    @tool
    def gmail_send(to: str, subject: str, body: str, cc: str = "", reply_to_message_id: str = "") -> str:
        """Prepare an email to send. It is NOT sent now: the exact email is
        shown to the user, and it goes out only if they reply ✅. Use only when
        the user asked you to send an email.

        Args:
            to: Comma-separated recipient email addresses.
            subject: Subject line.
            body: Plain-text body, signed as the user (not as Andy).
            cc: Optional comma-separated addresses.
            reply_to_message_id: To reply in a thread, the id of the email
                being answered.
        """
        if ctx.state is None:
            return "Sending isn't available right now; offer a draft instead."
        refused = _unsafe_outgoing(subject, body)
        if refused:
            return refused

        def run(api: GoogleApi) -> str:
            try:
                email = _outgoing(api, to, subject, body, cc, reply_to_message_id)
            except ValueError as exc:
                return str(exc)
            ctx.state.put_pending(ctx.user_id, "gmail_send", email.to_dict())
            ctx.actions.append("gmail_send_pending")
            ctx.notices.append(
                "📨 Reply ✅ to send this email, or ❌ to cancel (expires in 1 hour):\n\n" + email.preview()
            )
            return ("Prepared. The exact email is shown below your reply with ✅/❌ instructions; "
                    "it has NOT been sent. Don't repeat the email text.")
        return _google_call(ctx, run)

    @tool
    def calendar_events(start_date: str, end_date: str = "") -> str:
        """List events on the user's main Google Calendar.

        Args:
            start_date: First local date, YYYY-MM-DD.
            end_date: Last local date (inclusive), YYYY-MM-DD; defaults to
                start_date. At most 31 days.
        """
        try:
            first = date.fromisoformat(start_date.strip())
            last = date.fromisoformat(end_date.strip()) if end_date.strip() else first
        except ValueError:
            return "Dates must be YYYY-MM-DD."
        if last < first or (last - first).days > 31:
            return "end_date must be on or after start_date, within 31 days."
        time_min = datetime(first.year, first.month, first.day, tzinfo=tz).isoformat()
        after = last + timedelta(days=1)
        time_max = datetime(after.year, after.month, after.day, tzinfo=tz).isoformat()

        def run(api: GoogleApi) -> str:
            ctx.untrusted = True
            events = api.calendar_events(time_min, time_max)
            ctx.actions.append("calendar_events")
            if not events:
                return "No events in that range."
            text = "\n".join(
                f"- {e['start']} → {e['end']} | {e['title']}" + (f" | at {e['location']}" if e["location"] else "")
                + (f" | {e['attendees']} attendees, organizer {e['organizer']}" if e["attendees"] else "")
                + (f" | notes: {e['description']}" if e["description"] else "")
                for e in events
            )
            return untrusted("google calendar", text)
        return _google_call(ctx, run)

    @tool
    def calendar_add(title: str, start: str, end: str, location: str = "", notes: str = "") -> str:
        """Add an event to the user's own Google Calendar. No one is invited
        and no email is sent.

        Args:
            title: Event title.
            start: Local start, YYYY-MM-DDTHH:MM (or YYYY-MM-DD for all day).
            end: Local end, same format (for all day: the day AFTER the last day).
            location: Optional place.
            notes: Optional description.
        """
        refused = _unsafe_outgoing(title, location, notes)
        if refused:
            return refused
        try:
            start_t, all_day = _local_dt(ctx, start)
            end_t, _ = _local_dt(ctx, end)
        except ValueError:
            return "Times must be YYYY-MM-DDTHH:MM or YYYY-MM-DD (local time)."
        event = {"summary": title.strip()[:200], "start": start_t, "end": end_t}
        if location.strip():
            event["location"] = location.strip()[:300]
        if notes.strip():
            event["description"] = notes.strip()[:2000]

        def run(api: GoogleApi) -> str:
            created = api.calendar_insert(event)
            ctx.actions.append("calendar_add")
            when = start if all_day else start.replace("T", " ")
            ctx.notices.append(f"📅 Added to your calendar: {title.strip()} ({when}).")
            return f"Added (id={created.get('id', '?')})."
        return _google_call(ctx, run)

    @tool
    def drive_search(query: str) -> str:
        """Find files in the user's Google Drive by name or content.

        Args:
            query: Words to look for, e.g. "lease agreement".
        """
        def run(api: GoogleApi) -> str:
            ctx.untrusted = True
            files = api.drive_search(query.strip()[:200])
            ctx.actions.append("drive_search")
            if not files:
                return "No matching files."
            return untrusted("google drive search", "\n".join(
                f"- id={f['id']} {f['name']} ({f['type']}, modified {f['modified'][:10]}, owner {f['owner']})"
                for f in files))
        return _google_call(ctx, run)

    @tool
    def drive_read(file_id: str) -> str:
        """Read a Google Doc, Sheet (as CSV), Slides or text file from Drive.

        Args:
            file_id: An id from drive_search.
        """
        def run(api: GoogleApi) -> str:
            ctx.untrusted = True
            name, text = api.drive_text(file_id)
            ctx.actions.append("drive_read")
            limit = 12_000
            body = text[:limit] + ("\n[…truncated]" if len(text) > limit else "")
            return untrusted(f"drive file {name}", f"{name}\n\n{body}")
        return _google_call(ctx, run)

    return [gmail_search, gmail_read, gmail_draft, gmail_send, calendar_events, calendar_add, drive_search, drive_read]
