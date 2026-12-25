"""The morning calendar check: a nudge about events worth preparing for.

A daily schedule (template.yaml) runs a cron turn with :data:`TASK_TYPE`. The
runtime reads the next two weeks of the calendar, the model picks the few events
that need something done ahead (a gift, a booking, packing), and most days it
says nothing. The model gets no tools here: event text is written by other
people, so all it can do is word a message to the user.

Code, not the model, has the last word: frequent repeats, declined events and
events already mentioned are never shown to it, and it must sort every event into
a kind first, so "ordinary" ones and ones too far off are dropped here.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Any, Optional

from .google import untrusted

# The hyphen keeps it apart from reminder labels, which are [a-z0-9_].
TASK_TYPE = "calendar-check"
DAYS_AHEAD = 14
MAX_NUDGES = 3
KINDS = ("occasion", "travel", "performance", "paperwork")  # anything else is ordinary
EARLIEST_DAYS = 10  # further off than this, only travel is worth raising
MAX_MESSAGE_CHARS = 400
# A second mention only right before the event, and not soon after the first.
CLOSE_DAYS = 1
REPEAT_GAP_DAYS = 3
SIGN_IN_AGAIN = "sign-in"  # state key: when we last said Google needs sign-in
SIGN_IN_GAP_DAYS = 7
SIGN_IN_MESSAGE = (
    "I couldn't check your calendar this morning because your Google sign-in has expired. "
    "Ask me what's on your calendar and I'll send you a fresh sign-in link."
)

LINK_RE = re.compile(r"https?://|www\.|\b[\w-]+\.(?:com|net|org|io|co|app|example|link|xyz|info)\b", re.IGNORECASE)


@dataclass(frozen=True)
class Candidate:
    key: str  # remembers what was already mentioned
    line: str
    title: str
    days: int = 0


def day_session_id(user_id: str, now: datetime) -> str:
    """The relay's conversation id for today (``relay.core.session_id_for``), so
    the user can answer a nudge and Andy knows what it was about."""
    day = now.strftime("%Y%m%d")
    digest = hashlib.sha256(f"{user_id}|{day}".encode()).hexdigest()[:16]
    return f"signal-{user_id}-{day}-{digest}"


def window(now: datetime) -> tuple[str, str]:
    return now.isoformat(), (now + timedelta(days=DAYS_AHEAD)).isoformat()


def candidates(events: list[dict[str, Any]], mentioned: dict[str, str], now: datetime) -> list[Candidate]:
    """Events the model may consider. ``mentioned``: key -> ISO date last nudged."""
    series: dict[str, int] = {}
    for e in events:
        if e["series"]:
            series[e["series"]] = series.get(e["series"], 0) + 1
    out = []
    for e in events:
        if e["declined"] or e["kind"] in ("workingLocation", "focusTime"):
            continue
        if series.get(e["series"], 0) > 1:  # weekly or more often: routine
            continue
        all_day = len(e["start"]) == 10
        start = datetime.fromisoformat(e["start"])
        day = start.date() if all_day else start.astimezone(now.tzinfo).date()
        days = (day - now.date()).days
        if days < 0:  # already under way
            continue
        # A repeat is one event per date; a one-off keeps its key when it moves.
        key = f"{e['series']}|{day}" if e["series"] else e["id"]
        last = mentioned.get(key)
        if last and (days > CLOSE_DAYS or (now.date() - date.fromisoformat(last)).days < REPEAT_GAP_DAYS):
            continue
        when = f"{day:%A, %B} {day.day}" + ("" if all_day else f" at {start.astimezone(now.tzinfo):%H:%M}")
        away = {0: "today", 1: "tomorrow"}.get(days, f"in {days} days")
        line = f"{len(out) + 1}. {e['title']} | {when} ({away})"
        if e["location"]:
            line += f" | at {e['location'][:150]}"
        if e["attendees"]:
            line += f" | {e['attendees']} attendees"
        if e["series"]:
            line += " | repeats"
        if last:
            line += " | you already mentioned this earlier; only a last-minute reminder makes sense"
        if e["description"]:
            line += f" | notes: {' '.join(e['description'].split())[:200]}"
        out.append(Candidate(key, line, e["title"], days))
    return out


def build_prompt(found: list[Candidate]) -> str:
    return (
        "This is your automated morning look at the user's calendar: the user did not just message "
        "you. Decide which of these upcoming events, if any, deserve a message TODAY.\n\n"
        + untrusted("google calendar", "\n".join(c.line for c in found))
        + "\n\nFirst sort EVERY event into one kind:\n"
        "- occasion: a celebration or hosted event that calls for a gift, card, dish or hosting "
        "work (birthday, anniversary, holiday party, wedding, baby shower, potluck, hosting dinner)\n"
        "- travel: a flight, trip or stay\n"
        "- performance: the user must perform and should prepare (interview, exam, giving a talk)\n"
        "- paperwork: needs documents, forms or a renewal (passport, visa, taxes, closing)\n"
        "- ordinary: everything else. That includes meetings, all-hands, calls, classes, workouts, "
        "haircuts, checkups, repairs, errands, movies, and any breakfast, lunch, dinner, drinks or "
        "coffee with someone, family included, unless the title says it's an occasion. Being "
        "tomorrow doesn't make an event important.\n\n"
        "Then, for each event that is not ordinary, write a message: one or two short, friendly "
        "sentences that name the event, its day and the one most useful thing to do now, with no "
        "links. Use what you remember about the user and the people involved (above), but don't "
        "invent details such as a dress code or a gift exchange; suggest or ask instead. Leave the "
        "message empty for ordinary events, and for a repeating event that needs nothing.\n\n"
        "Reply with only a JSON array covering every event, the most important first, "
        "where event is its number in the list: "
        '[{"event": 1, "kind": "ordinary", "message": ""}]'
    )


def parse_reply(text: str, found: list[Candidate]) -> list[tuple[Candidate, str]]:
    """The model's picks. Raises ``ValueError`` when the reply isn't usable."""
    match = re.search(r"\[.*\]", text or "", re.DOTALL)
    if not match:
        raise ValueError("no JSON array in the reply")
    picks: list[tuple[Candidate, str]] = []
    recognized = 0
    for item in json.loads(match.group(0)):
        event = _find(item.get("event"), found) if isinstance(item, dict) else None
        if event is None:
            continue
        recognized += 1
        kind, message = item.get("kind"), str(item.get("message") or "").strip()
        if kind not in KINDS or (event.days > EARLIEST_DAYS and kind != "travel"):
            continue
        # Links could only have come from the event text, i.e. from someone else.
        if message and not LINK_RE.search(message) and all(event is not c for c, _ in picks):
            picks.append((event, message[:MAX_MESSAGE_CHARS]))
    if not recognized:
        raise ValueError("the reply names no listed event")  # not the same as a quiet day
    return picks[:MAX_NUDGES]


def _find(ref: Any, found: list[Candidate]) -> Optional[Candidate]:
    """The event the model means: its number, or sometimes its title."""
    text = str(ref).strip()
    if text.isdigit():
        return found[int(text) - 1] if 1 <= int(text) <= len(found) else None
    return next((c for c in found if c.title.strip().lower() == text.lower()), None)
