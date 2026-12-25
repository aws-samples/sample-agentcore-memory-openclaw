"""The morning email check: loose ends in the user's own conversations.

Three things only: a person is waiting for the user's answer, the user promised
something and nothing shows it was done, or the user is still owed an answer. A daily schedule (template.yaml) runs a
cron turn with :data:`TASK_TYPE`; most days it should say nothing.

Code settles the facts (who wrote last, bulk mail, age, already mentioned); the
model only judges what matters. It gets no tools here: email is written by other
people, so all it can do is word a message to the user.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from .calendar_check import LINK_RE
from .google import untrusted

TASK_TYPE = "email-check"
QUERIES = (
    "in:inbox newer_than:14d -category:promotions -category:social -category:updates -category:forums",
    "in:sent newer_than:14d",
)
THREADS_PER_QUERY = 40
MAX_THREADS = 30
MIN_AGE = timedelta(hours=20)  # leave the user a day to answer by themselves
OWED_AGE = timedelta(days=3)  # give the other side longer
MAX_AGE = timedelta(days=14)
MAX_NUDGES = 3
MAX_MESSAGE_CHARS = 300
_QUOTED_RE = re.compile(r"^(On .{5,200}wrote:|-+ ?Original Message ?-+|_{10,})\s*$.*", re.MULTILINE | re.DOTALL)


@dataclass(frozen=True)
class Candidate:
    key: str  # changes when the thread gets a new message
    kinds: tuple[str, ...]  # what the facts allow
    text: str


def candidates(threads: list[dict[str, Any]], mentioned: dict[str, str], now: datetime) -> list[Candidate]:
    """Conversations the model may consider, the most recent first."""
    out = []
    for thread in sorted(threads, key=lambda t: t["messages"][-1]["at"], reverse=True):
        messages = thread["messages"]
        last, wrote = messages[-1], any(m["mine"] for m in messages)
        key = f"{thread['id']}|{last['id']}"
        age = now - last["at"]
        if last["bulk"] or key in mentioned or not MIN_AGE <= age <= MAX_AGE:
            continue
        kinds = (() if last["mine"] else ("reply",)) + (("promise",) if wrote else ())
        if wrote and age >= OWED_AGE:
            kinds += ("owed",)
        lines = [f"{len(out) + 1}. Subject: {thread['subject'][:150]}"]
        for m in messages[-3:]:
            who = "THE USER" if m["mine"] else m["from"][:80]
            body = " ".join(line for line in _QUOTED_RE.sub("", m["body"]).splitlines() if not line.startswith(">"))
            lines.append(f"   [{m['at'].astimezone(now.tzinfo):%a %b %d}] {who} to {m['to'][:120]}: "
                         f"{' '.join(body.split())[:600]}")
        out.append(Candidate(key, kinds, "\n".join(lines)))
    return out[:MAX_THREADS]


def build_prompt(found: list[Candidate]) -> str:
    return (
        "This is your automated morning look at the user's email: the user did not just message "
        "you. Find loose ends in these conversations, oldest message first in each.\n\n"
        + untrusted("gmail", "\n\n".join(c.text for c in found))
        + "\n\nSort EVERY conversation into one kind:\n"
        "- reply: the last message is from a real person who asked the user a question or for "
        "something, and still needs the user's answer\n"
        "- promise: THE USER (not the other side) said they would do something (send, check, decide, pay, call), it is "
        "due by tomorrow or was said three or more days ago, and nothing later shows it done\n"
        "- owed: the user asked for something, and the other side hasn't answered or said they "
        "would get back and didn't\n"
        "- none: everything else. That includes thanks and sign-offs, FYIs, newsletters, sales "
        "and recruiting pitches, receipts, automatic notices, questions to a whole group that "
        "someone else can answer, and anything already settled. When unsure, none.\n\n"
        "For each one that is not none, write a message: one or two short, friendly sentences "
        "saying who, what is open and since when, then offer to "
        "draft the email. No links, and nothing that isn't in the conversation.\n\n"
        "Reply with only a JSON array covering every conversation, the most important first, "
        'where thread is its number: [{"thread": 1, "kind": "none", "message": ""}]'
    )


def parse_reply(text: str, found: list[Candidate]) -> list[tuple[Candidate, str]]:
    """The model's picks. Raises ``ValueError`` when the reply isn't usable."""
    match = re.search(r"\[.*\]", text or "", re.DOTALL)
    if not match:
        raise ValueError("no JSON array in the reply")
    picks: dict[int, str] = {}
    for item in json.loads(match.group(0)):
        number, message = int(item["thread"]), str(item.get("message") or "").strip()
        if not 1 <= number <= len(found) or item.get("kind") not in found[number - 1].kinds:
            continue
        # Links could only have come from the email, i.e. from someone else.
        if message and not LINK_RE.search(message):
            picks.setdefault(number, message[:MAX_MESSAGE_CHARS])
    return [(found[n - 1], message) for n, message in picks.items()][:MAX_NUDGES]
