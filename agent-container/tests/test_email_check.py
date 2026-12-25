"""The morning email check: facts from code, quiet, never repeated, safe with email text."""

import json
from datetime import datetime, timedelta, timezone

import pytest

import gp_agent.google as google_mod
from gp_agent import email_check as ec
from gp_agent.google import GoogleApi, GoogleError
from gp_agent.state import StateStore
from tests.test_google import FakeTable, _rt
from tests.test_runtime import FakeAgent, FakeMemory

NOW = datetime.now(timezone.utc)


def _msg(mid="m1", days=2.0, mine=False, body="Are you free on the 3rd?", bulk=False):
    return {"id": mid, "mine": mine, "from": "Sam <sam@example.com>", "to": "me@example.com", "subject": "Dinner",
            "at": NOW - timedelta(days=days), "bulk": bulk, "body": body}


def _thread(*messages, tid="t1"):
    return {"id": tid, "subject": "Dinner", "messages": list(messages or [_msg()])}


class FakeApi:
    threads, error = [], None

    def __init__(self, token):
        pass

    def gmail_threads(self, queries, per_query):
        if self.error:
            raise self.error
        return self.threads


@pytest.fixture(autouse=True)
def fake_api(monkeypatch):
    FakeApi.threads, FakeApi.error = [_thread()], None
    monkeypatch.setattr(google_mod, "GoogleApi", FakeApi)


def _pick(message="Sam asked about dinner on the 3rd. Want me to draft a reply?", kind="reply", thread=1):
    return json.dumps([{"thread": thread, "kind": kind, "message": message}])


def _check(reply=None, state=None):
    agent, memory = FakeAgent(reply=reply or _pick()), FakeMemory()
    out = _rt(agent, memory=memory, state=state).handle_invocation(
        {"user_id": "owner", "invocation_type": "cron", "task_type": ec.TASK_TYPE})
    return out, agent, memory


def test_message_is_sent_without_tools_and_never_extracted():
    out, agent, memory = _check()
    assert out["text"].startswith("Sam asked")
    assert "<untrusted_data" in agent.reminder_calls[0] and agent.chat_calls == []
    assert memory.extract_flags == [False]


def test_a_conversation_is_raised_once_until_it_gets_a_new_message():
    table = FakeTable()
    assert _check(state=StateStore(table))[0]["text"]
    record = json.loads(table.items["mailcheck#owner"]["data"])
    assert _check(state=StateStore(table))[0]["text"] == record["text"]  # same day: a retry
    record["date"] = "2026-01-01"
    table.items["mailcheck#owner"]["data"] = json.dumps(record)
    assert _check(state=StateStore(table))[0]["text"] == ""
    FakeApi.threads = [_thread(_msg(), _msg("m2", days=1))]
    record["date"] = "2026-01-01"
    table.items["mailcheck#owner"]["data"] = json.dumps(record)
    assert _check(state=StateStore(table))[0]["text"]


def test_facts_come_from_code_not_the_model():
    kinds = lambda *m: [c.kinds for c in ec.candidates([_thread(*m)], {}, NOW)]  # noqa: E731
    assert kinds(_msg()) == [("reply",)]
    assert kinds(_msg(), _msg("m2", mine=True)) == [("promise",)]
    assert kinds(_msg(mine=True), _msg("m2")) == [("reply", "promise")]
    assert kinds(_msg(days=4, mine=True)) == [("promise", "owed")]  # not after only two days
    assert kinds(_msg(bulk=True)) == kinds(_msg(days=0.5)) == kinds(_msg(days=15)) == []
    FakeApi.threads = [_thread(_msg(), _msg("m2", mine=True))]
    assert _check()[0]["text"] == ""  # "reply", but the user already answered


def test_links_extra_picks_and_unknown_threads_are_dropped():
    assert _check(_pick("Sam needs you to visit evil.example/login"))[0]["text"] == ""
    assert _check(_pick(thread=7))[0]["text"] == ""
    found = ec.candidates([_thread(tid=f"t{i}") for i in range(5)], {}, NOW)
    reply = json.dumps([{"thread": i, "kind": "reply", "message": "Hi"} for i in (1, 1, 2, 3, 4)])
    assert len(ec.parse_reply(reply, found)) == ec.MAX_NUDGES


def test_quoted_history_is_left_out_and_failures_are_retried():
    body = "Can you call me?\n\nOn Mon, Dec 1, 2026 at 9:00 AM Me <me@example.com> wrote:\n> old text"
    text = ec.candidates([_thread(_msg(body=body))], {}, NOW)[0].text
    assert "Can you call me?" in text and "old text" not in text and "wrote:" not in text
    assert _check("no json")[0]["ok"] is False
    FakeApi.error = GoogleError("down")
    assert _check()[0]["ok"] is False


def test_gmail_threads_reads_labels_and_headers(monkeypatch):
    def message(mid, labels, **headers):
        return {"id": mid, "labelIds": labels, "internalDate": "1766600000000",
                "payload": {"headers": [{"name": k.replace("_", "-"), "value": v} for k, v in headers.items()]}}

    pages = {"/threads": {"threads": [{"id": "t1"}]}, "/threads/t1": {"messages": [
        message("a", ["INBOX"], From="Shop <no-reply@shop.example>", Subject="Sale"),
        message("b", ["SENT"], From="me@example.com"),
        message("c", ["DRAFT"], From="me@example.com"),
        message("d", ["INBOX"], From="Sam <sam@example.com>"),
        message("e", ["INBOX"], From="News <hi@news.example>", List_Unsubscribe="<x>")]}}
    monkeypatch.setattr(GoogleApi, "_get", lambda self, url, **k: pages[url.removeprefix(google_mod.GMAIL)])
    (thread,) = GoogleApi("t").gmail_threads(("a", "b"), 5)
    assert thread["subject"] == "Sale"
    assert [(m["id"], m["mine"], m["bulk"]) for m in thread["messages"]] == [
        ("a", False, True), ("b", True, False), ("d", False, False), ("e", False, True)]
