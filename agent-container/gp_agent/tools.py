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

from gp_privacy.detect import find_sensitive, redact_without_vault

from . import page, recap
from .google import GoogleApi, GoogleError, NotConnected, OutgoingEmail, untrusted
from .mailrank import rank
from .memory import MemoryContextRecord
from .news import (MAX_FOCUS_CHARS, MAX_NAME_CHARS, MAX_SITES, MAX_TOPICS, FeedError, NewsSettings,
                   fetch_all, find_feed, find_site, new_topic)
from .scheduling import ReminderScheduler, validate_schedule_expression
from .web import SEARCHES_PER_TURN, WebSearch, WebSearchError, format_results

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
    news: Any = None  # gp_agent.news.NewsStore
    write: Optional[Callable[[str], str]] = None  # one model call without tools, for news recaps
    links: list[str] = field(default_factory=list)  # that read_page may open, besides the saved ones
    actions: list[str] = field(default_factory=list)  # audit trail for metadata/logs
    # Set once the turn has read third-party content (email, calendar, Drive, web).
    untrusted: bool = False
    # Text appended verbatim to the reply by the runtime, not the model: sign-in
    # links and the exact email awaiting approval can't be mangled or hidden.
    notices: list[str] = field(default_factory=list)
    # The action waiting in this reply: its id, and the notice to react to.
    approval: Optional[dict[str, str]] = None
    _google_token: Optional[str] = None
    _google_link_sent: bool = False  # one sign-in session per turn

    def show_links(self, links: list[str]) -> None:
        """Let read_page open these, in this turn and later ones."""
        self.links += links
        page.note_links(self.state, self.user_id, links)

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
                "Not allowed in a turn that read email, calendar, Drive or web content (it could "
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

    @tool
    def web_search(query: str, max_results: int = 5) -> str:
        """Search the public web for current information. Returns a title, URL,
        date and short extract per result. Use it for facts that may have
        changed, or that you are not sure of. Always give the URL of every
        result you use in your reply.

        Args:
            query: Plain keywords, under 200 characters. Put the year in the
                query when recency matters.
            max_results: How many results to return, 1-5.
        """
        if ctx.count("web_search") >= SEARCHES_PER_TURN:
            return (f"Search limit for this turn ({SEARCHES_PER_TURN}) is reached. "
                    "Answer from the results you already have.")
        if "⟦" in query or find_sensitive(query):
            return "Refused: that query contains a vault value, ID, card, account number or password."
        ctx.actions.append("web_search")  # before the call: failures count towards the limit
        try:
            rows = WebSearch().search(query, max_results)
        except WebSearchError as exc:
            return str(exc)
        if not rows:
            return "No web results."
        ctx.untrusted = True
        ctx.show_links([row["url"] for row in rows if row["url"]])
        return untrusted("web search results", format_results(rows))

    @tool
    def read_page(url: str) -> str:
        """Open a public web page and read its text. Use it when a search extract
        isn't enough (hours, a recipe, details of an article), or when the user
        sends a link or names a page. Without its address, find it with
        web_search first, then open the best result; don't ask for the link.

        Args:
            url: The full address, copied exactly from the user's message, a
                search result, the news or a page you read. You can't open
                addresses you made up or links from emails.
        """
        if ctx.count("read_page") >= page.PAGES_PER_TURN:
            return f"Page limit for this turn ({page.PAGES_PER_TURN}) is reached. Answer from what you have."
        link = page.known(url, ctx.links, ctx.state, ctx.user_id)
        if not link:
            return ("Refused: you can only open an exact link from the user's message, a search, the news or a "
                    "page you read. Use web_search to find the page, then open the result.")
        ctx.actions.append("read_page")  # before the download: failures count towards the limit
        try:
            found = page.read(link)
        except page.PageError as exc:
            return f"{exc} Tell the user, and give them the link to open themselves: {link}"
        ctx.untrusted = True
        ctx.show_links([address for _, address in found.links])
        return untrusted("web page", page.format_page(found))

    core = [schedule_reminder, list_reminders, cancel_reminder, remember,
            search_memories, forget_memory, vault_items, web_search, read_page]
    if ctx.news is not None:
        core += build_news_tools(ctx)
    if ctx.google is None:
        return core
    return core + build_google_tools(ctx)


# ---------------------------------------------------------------------------
# News
# ---------------------------------------------------------------------------
NEWS_HEADLINES = 40


def _apply_news_change(s: NewsSettings, action: str, topic: str, value: str, position: int) -> str:
    """Change ``s`` and say what was done; :class:`FeedError` when it can't be."""
    if action in ("turn_on", "turn_off"):
        s.enabled = action == "turn_on"
        return f"digest turned {'on' if s.enabled else 'off'}"
    if action == "recap_day":
        day = value.strip().lower()
        if day not in (*recap.WEEKDAYS, "off"):
            raise FeedError("Give a weekday, or off.")
        s.recap_day = "" if day == "off" else day
        return f"week in review {'on ' + day.capitalize() + 's' if s.recap_day else 'turned off'}"
    if not topic:
        raise FeedError("Which topic?")
    place = position - 1 if 1 <= position <= len(s.topics) else len(s.topics)
    if action == "add_topic":
        if any(t["name"].lower() == topic.lower() for t in s.topics):
            raise FeedError(f"Already following {topic}.")
        if len(s.topics) >= MAX_TOPICS:
            raise FeedError(f"Already following {MAX_TOPICS} topics; the user must drop one first.")
        s.topics.insert(place, new_topic(topic))
        return f"added {topic} (number {place + 1} of {len(s.topics)})"
    found = s.find(topic)
    if found is None:
        for t in s.topics:
            if any(x["name"].lower() == topic.lower() for x in t["sites"]):
                raise FeedError(f"That is a site of {t['name']}, not a topic. Use the site actions with that topic.")
        raise FeedError("No single topic matches that name. The topics are: "
                        + ", ".join(t["name"] for t in s.topics) + ".")
    name = found["name"]
    if action == "remove_topic":
        s.topics.remove(found)
        return f"removed {name}"
    if action == "move_topic":
        s.topics.remove(found)
        s.topics.insert(place, found)
        return f"moved {name} to number {s.topics.index(found) + 1}"
    if action == "rename_topic" and value:
        found["was"] = [*found.get("was", []), name]  # saved stories keep the name of their day
        found["name"] = " ".join(value.split())[:MAX_NAME_CHARS]
        return f"renamed {name} to {found['name']}"
    if action == "set_focus":
        found["focus"] = " ".join(value.split())[:MAX_FOCUS_CHARS]
        return f"{name} focus: {found['focus'] or 'cleared'}"
    known = find_site(found, value) if value else None
    if action in ("prefer_site", "unprefer_site") and known:
        known["preferred"] = action == "prefer_site"
        return f"{known['name']} is {'now' if known['preferred'] else 'no longer'} preferred for {name}"
    if action == "add_site" and known:
        raise FeedError(f"{name} already includes {known['name']}.")
    if action in ("add_site", "prefer_site") and value:
        if len(found["sites"]) >= MAX_SITES:
            raise FeedError(f"{name} already has {MAX_SITES} sites; the user must drop one first.")
        site = find_feed(value)
        prefer = action == "prefer_site"
        found["sites"].append({**site, "preferred": prefer})
        return f"added {site['name']} to {name}" + (" as a preferred source" if prefer else "")
    if action == "remove_site" and value:
        if not known:
            raise FeedError(f"No single site of {name} matches that name. See news_settings.")
        found["sites"].remove(known)
        return f"removed {known['name']} from {name}" + ("" if found["sites"] else " (it now uses news search)")
    raise FeedError("That change isn't possible: check the action and give its value.")


def build_news_tools(ctx: TurnContext) -> list[Any]:
    def _guard(fn: Callable[[], str]) -> str:
        try:
            return fn()
        except FeedError as exc:
            return str(exc)
        except Exception:  # noqa: BLE001
            logger.warning("News tool failed", exc_info=True)
            return "News settings are unavailable right now."

    @tool
    def news_settings() -> str:
        """Show the user's morning news digest: on or off, and its topics in
        order with their focus and sites. Look here first when a name might
        be one of the sites, not a topic."""
        def run() -> str:
            s = ctx.news.get(ctx.user_id)
            lines = [f"Digest: {'on' if s.enabled else 'off'}. Week in review: {s.recap_day or 'off'}. "
                     "Topics, broadest first:"]
            for n, t in enumerate(s.topics, 1):
                sites = ", ".join([f["name"] + (" (preferred)" if f.get("preferred") else "") for f in t["sites"]]
                                  + (["news search"] if t["search"] or not t["sites"] else []))
                lines.append(f"{n}. {t['name']}" + (f" (focus: {t['focus']})" if t["focus"] else "") + f" | {sites}")
            return "\n".join(lines)
        return _guard(run)

    @tool
    def news_change(action: str, topic: str = "", value: str = "", position: int = 0) -> str:
        """Change the user's morning news digest, when they ask. One change per
        call; call it again for more.

        Args:
            action: One of
                add_topic: follow a new topic. Any subject works; its news is
                    found by search, so no site is needed.
                remove_topic: stop following a topic.
                move_topic: put a topic at ``position``.
                rename_topic: ``value`` is the new name.
                set_focus: ``value`` says what the user wants more or less of
                    within the topic, e.g. "mostly AI, no crypto". It replaces
                    the old focus; empty clears it.
                add_site: also read a site for the topic. ``value`` is its
                    address, e.g. "wired.com". Use one you know; no web search.
                remove_site: ``value`` is the site's name in news_settings.
                prefer_site: favor a site when choosing stories and links for
                    the topic, e.g. the BBC for world news. ``value`` is its
                    name, or its address if the topic doesn't have it yet.
                unprefer_site: ``value`` is the site's name.
                turn_off, turn_on: stop or restart the whole digest.
                recap_day: the weekday when the digest is a review of the
                    week instead. ``value`` is the day, or "off". No topic.
            topic: The topic's name, short and specific, e.g. "Formula 1".
            value: See the action.
            position: Place in the order, 1 = first; for add_topic and
                move_topic. A story that fits several topics goes in the
                earliest one, so broad topics come first. 0 adds it last.
        """
        if ctx.untrusted:
            return ("Not allowed in a turn that read email, calendar, Drive, news or web content. Ask "
                    "the user to repeat the request in a new message.")
        if find_sensitive(f"{topic} {value}") or "⟦" in topic + value:
            return "Refused: that contains an ID, card, account number or password."

        def run() -> str:
            s = ctx.news.get(ctx.user_id)
            done = _apply_news_change(s, action.strip().lower(), " ".join(topic.split())[:MAX_NAME_CHARS],
                                      value.strip(), position)
            ctx.news.put(ctx.user_id, s)
            ctx.actions.append("news_change")
            ctx.notices.append(f"📰 News updated: {done}")
            return f"Saved: {done}. It applies from the next morning digest."
        return _guard(run)

    @tool
    def news_latest(about: str = "") -> str:
        """Recent headlines from the user's news topics, for "what's in the
        news". For anything else, or more detail on a story, use web_search.

        Args:
            about: One of their topics, or words to look for, e.g. "openai".
                Empty for all topics.
        """
        def run() -> str:
            ctx.untrusted = True
            s = ctx.news.get(ctx.user_id)
            one = s.find(about) if about.strip() else None
            items, _ = fetch_all([one] if one else s.topics, ctx.now)
            ctx.actions.append("news_latest")
            words = [] if one else [w for w in re.findall(r"\w+", about.lower()) if len(w) > 1]
            if words:
                items = [i for i in items if any(re.search(rf"\b{re.escape(w)}", f"{i.title} {i.summary}".lower())
                                                 for w in words)]
            if not items:
                return "No matching headlines in the last day. Try web_search."
            # Take turns between sites, so one busy feed can't fill the list.
            seen: dict[str, int] = {}
            order = []
            for i in items:
                seen[i.source] = seen.get(i.source, 0) + 1
                order.append((seen[i.source], i))
            picked = [i for _, i in sorted(order, key=lambda pair: pair[0])[:NEWS_HEADLINES]]
            ctx.show_links([i.link for i in picked])
            return untrusted("news feeds", "\n".join(
                f"- [{i.topic}: {i.source}] {i.title} | {i.link}" + (f" | {i.summary[:150]}" if i.summary else "")
                for i in picked))
        return _guard(run)

    @tool
    def news_catch_up(since: str = "", until: str = "") -> str:
        """Send the user a recap of the news of several days: what they missed
        ("catch me up", "what did I miss since Tuesday") or a past period
        ("the news last week", "what happened in March"). At most 31 days at a
        time. For today's news alone, use news_latest.

        Args:
            since: First day to cover, YYYY-MM-DD, when they name one. Empty
                covers the days since they last wrote.
            until: Last day to cover, YYYY-MM-DD, for a past period. Empty
                means today.
        """
        if ctx.count("news_catch_up"):
            return "Already done this turn."

        def run() -> str:
            today = ctx.now.date()
            try:
                first = date.fromisoformat(since.strip()) if since.strip() else None
                last = min(date.fromisoformat(until.strip()), today) if until.strip() else today
            except ValueError:
                return "Give since and until as YYYY-MM-DD."
            if first is None:
                first = (last - timedelta(days=recap.WEEK_DAYS - 1) if last < today
                         else recap.catch_up_start(ctx.state, ctx.user_id, today))
            if first > last:
                return "since must be on or before until, and not in the future."
            if (last - first).days >= recap.MAX_DAYS:
                return f"At most {recap.MAX_DAYS} days at a time. Ask the user which week or month they want."
            told = recap.read_days(ctx.state, ctx.user_id, first, last)
            if not told:
                return "No digests are saved for those days, so there is nothing to recap. Offer news_latest."
            ctx.untrusted = True
            text = recap.catch_up(told, today, ctx.news.get(ctx.user_id).topics, ctx.write)
            ctx.actions.append("news_catch_up")
            ctx.show_links(page.links_in(text))  # they come from the archive, not the model
            ctx.notices.append(text.replace("**", ""))  # notices are sent as plain text
            late = (f" Saved news only starts on {told[0].day:%A, %b} {told[0].day.day}; say so."
                    if told[0].day > first else "")
            return ("The recap is added below your reply automatically. Reply with one short sentence "
                    "and don't repeat or guess its content." + late)
        return _guard(run)

    return [news_settings, news_change, news_latest] + ([news_catch_up] if ctx.state and ctx.write else [])


# ---------------------------------------------------------------------------
# Google (Gmail, Calendar, Drive)
# ---------------------------------------------------------------------------
FIND_QUERIES = 4  # Gmail searches per gmail_find
FIND_PER_QUERY = 25
FIND_CANDIDATES = 40  # emails read and ranked
FIND_RESULTS = 8
FINDS_PER_TURN = 2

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


def _event_time(value: dict[str, str], tz: Any) -> tuple[datetime, bool]:
    """A Calendar start/end as naive local time; bool = all-day."""
    if value.get("date"):
        return datetime.fromisoformat(value["date"]), True
    return datetime.fromisoformat(value["dateTime"]).astimezone(tz).replace(tzinfo=None), False


def _when_text(start: datetime, end: datetime, all_day: bool) -> str:
    if all_day:
        last = end - timedelta(days=1)  # Calendar's all-day end is exclusive
        text = f"{start:%a %b} {start.day}, {start.year}"
        return text + (f" to {last:%a %b} {last.day}" if last > start else "") + " (all day)"
    text = f"{start:%a %b} {start.day}, {start.year}, {start:%H:%M} to "
    return text + ("" if end.date() == start.date() else f"{end:%a %b} {end.day}, ") + f"{end:%H:%M}"


# In every message that waits for a 👍; the runtime uses it to spot imitations.
APPROVE = "React to this message with 👍"


def _await_approval(ctx: TurnContext, kind: str, data: dict[str, Any], notice: str) -> bool:
    """Store an action and show it: a 👍 on that very message runs it. False
    when this turn already has one."""
    if ctx.approval:
        return False
    ctx.approval = {"id": ctx.state.put_pending(ctx.user_id, kind, data), "notice": notice}
    ctx.notices.append(notice)  # after saving: never show an action that can't be approved
    ctx.actions.append(f"{kind}_pending")
    return True


ONE_APPROVAL = ("Not prepared: this reply already shows an action waiting for the user's 👍, and only one "
                "fits in a reply. Tell the user you'll prepare this one next.")


def build_google_tools(ctx: TurnContext) -> list[Any]:
    tz = ctx.now.tzinfo

    @tool
    def gmail_search(query: str, max_results: int = 10) -> str:
        """List the user's Gmail messages: unread, today's, or everything from
        one sender or date range. Returns sender, subject, date, a snippet and
        an id per message (use gmail_read for the full text). To find a
        particular email or a fact in the mail, use gmail_find.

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
    def gmail_find(queries: list[str], keywords: str) -> str:
        """Find an email, or a fact in the user's mail: flights, receipts, a
        lease, "what did Maya say about the venue". Runs several Gmail
        searches, then ranks the full text of the matches and returns the best
        passages, one per thread. To list mail (unread, today's, everything
        from one sender) use gmail_search.

        Args:
            queries: 2-4 short Gmail searches (1-3 words each). Gmail returns
                only emails containing every word, and the email may not use the
                user's words. So make at least one search with only the kind of
                email, without the place, person or topic the user named.
                after:/before: mean when the email was sent, not when the event
                happens. For a hotel in Paris in May:
                ["Paris hotel", "(reservation OR booking) (hotel OR check-in)",
                "from:booking.com", "CDG OR Marriott"].
            keywords: Words the email itself probably contains, used for
                ranking (no Gmail operators), e.g. "rooftop terrace party venue".
        """
        wanted = list(dict.fromkeys(q.strip()[:300] for q in queries if q.strip()))[:FIND_QUERIES]
        if not wanted:
            return "Give at least one Gmail search."
        if ctx.count("gmail_find") >= FINDS_PER_TURN:
            return (f"Limit for this turn ({FINDS_PER_TURN}) is reached. Answer from the results "
                    "you have, or ask the user for another detail.")

        def run(api: GoogleApi) -> str:
            ctx.untrusted = True
            emails = api.gmail_fetch_matches(wanted, FIND_PER_QUERY, FIND_CANDIDATES)
            ctx.actions.append("gmail_find")
            if not emails:
                return "No matching emails. Try broader searches."
            # Mask before ranking: a passage could cut a number in half, and
            # half a card number is no longer recognized as one.
            for e in emails:
                e["body"] = redact_without_vault(e["body"])[0]
            rows = rank(emails, keywords, FIND_RESULTS)
            text = "\n".join(
                f"- id={r['id']} {r['date']} | from: {r['from']} | subject: {r['subject']} | {r['passage']}"
                for r in rows
            )
            return untrusted("gmail search results", text)
        return _google_call(ctx, run)

    @tool
    def gmail_read(message_id: str) -> str:
        """Read one email in full (headers, text, attachment names).

        Args:
            message_id: An id from gmail_search or gmail_find.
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
        shown to the user, and it goes out only if they react to it with 👍. Use only when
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
            if not _await_approval(
                    ctx, "gmail_send", email.to_dict(),
                    f"📨 {APPROVE} to send this email, or 👎 to cancel "
                    "(expires in 1 hour):\n\n" + email.preview()):
                return ONE_APPROVAL
            return ("Prepared. The exact email is shown below your reply, for the user to react to; "
                    "it has NOT been sent. Don't repeat the email text.")
        return _google_call(ctx, run)

    @tool
    def calendar_events(start_date: str, end_date: str = "") -> str:
        """List events on the user's main Google Calendar, with their ids.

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
                f"- id={e['id']} {e['start']} → {e['end']} | {e['title']}"
                + (f" | at {e['location']}" if e["location"] else "")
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
    def calendar_change(event_id: str, title: str = "", start: str = "", end: str = "",
                        location: str = "", notes: str = "") -> str:
        """Prepare a change to an existing calendar event: move, rename, or edit
        its place or notes. It is NOT changed now: the exact change is shown to
        the user, and happens only if they react to it with 👍. For a repeating event it
        changes that one occurrence. It can't delete events or change guests.

        Args:
            event_id: The id from calendar_events.
            title: New title. Leave any field empty to keep it as it is.
            start: New local start, YYYY-MM-DDTHH:MM (or YYYY-MM-DD for all day).
            end: New local end, same format (for all day: the day AFTER the last
                day). Leave empty to keep the event's length.
            location: New place.
            notes: New description; replaces the old one.
        """
        if ctx.state is None:
            return "Changing events isn't available right now."
        refused = _unsafe_outgoing(title, location, notes)
        if refused:
            return refused

        def run(api: GoogleApi) -> str:
            ctx.untrusted = True
            event = api.calendar_event(event_id)
            guests = [a for a in event.get("attendees") or [] if not a.get("self")]
            if guests and not (event.get("organizer") or {}).get("self"):
                return ("Not prepared: someone else organizes this event, so the user has to ask "
                        "them to change it. Offer to draft that email.")
            changes: dict[str, Any] = {}
            lines = []
            for key, label, new, limit in (("summary", "Title", title, 200), ("location", "Place", location, 300),
                                           ("description", "Notes", notes, 2000)):
                new = new.strip()[:limit]
                if new and new != event.get(key, ""):
                    changes[key] = new
                    lines.append(f"{label}: {new}")
            old_start, old_all_day = _event_time(event["start"], tz)
            old_end, _ = _event_time(event["end"], tz)
            if start.strip() or end.strip():
                try:
                    new_start, all_day = (_event_time(_local_dt(ctx, start)[0], tz) if start.strip()
                                          else (old_start, old_all_day))
                    if end.strip():
                        new_end, end_all_day = _event_time(_local_dt(ctx, end)[0], tz)
                    elif all_day != old_all_day:
                        return "Give the end too when switching between all-day and timed."
                    else:
                        new_end, end_all_day = new_start + (old_end - old_start), all_day
                except ValueError:
                    return "Times must be YYYY-MM-DDTHH:MM or YYYY-MM-DD (local time)."
                if all_day != end_all_day or new_end <= new_start:
                    return "The end must be after the start, in the same format."
                if (new_start, new_end, all_day) != (old_start, old_end, old_all_day):
                    for key, value in (("start", new_start), ("end", new_end)):
                        # Null the other form: a patch merges, and an event
                        # can't have both a date and a time.
                        changes[key] = (
                            {"date": f"{value:%Y-%m-%d}", "dateTime": None, "timeZone": None} if all_day else
                            {"date": None, "dateTime": f"{value:%Y-%m-%dT%H:%M:00}", "timeZone": str(tz)})
                    lines.append(f"When: {_when_text(new_start, new_end, all_day)}")
            if not changes:
                return "Nothing to change: the event already looks like that."
            name = event.get("summary") or "(no title)"
            if event.get("recurringEventId"):
                lines.append("Only this occurrence of the repeating event changes.")
            if guests:
                lines.append(f"{len(guests)} other guest(s) will see the change, but won't be emailed.")
            if not _await_approval(
                    ctx, "calendar_change",
                    {"event_id": event["id"], "title": changes.get("summary", name), "changes": changes},
                    f"📅 {APPROVE} to make this change, or 👎 to cancel (expires in 1 hour):\n\n"
                    f"{name}\nNow: {_when_text(old_start, old_end, old_all_day)}\n\nChange to\n" + "\n".join(lines)):
                return ONE_APPROVAL
            return ("Prepared. The exact change is shown below your reply, for the user to react to; "
                    "the event has NOT been changed yet. Say it's ready for their 👍, never that "
                    "it's changed. Don't repeat the details.")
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

    return [gmail_search, gmail_find, gmail_read, gmail_draft, gmail_send, calendar_events, calendar_add,
            calendar_change, drive_search, drive_read]
