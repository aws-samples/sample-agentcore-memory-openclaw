"""Tests for gp_agent.runtime (per-turn orchestration) with injected fakes."""

from __future__ import annotations

from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from gp_agent.identity import is_valid_user_id, resolve_within
from gp_agent.memory import Confidence, MemoryContextRecord
from gp_agent.runtime import AgentRuntime, now_hint
from gp_agent.scheduling import Reminder

PACIFIC = ZoneInfo("America/Los_Angeles")


class FakeMemory:
    def __init__(self, records=None, persist_ok=True, history=None):
        self.records = records or []
        self.persist_ok = persist_ok
        self.history = history or []
        self.retrieved = []
        self.persisted = []
        self.remembered = []
        self.forgotten = []
        self.history_calls = []

    def retrieve(self, user_id, query, **kwargs):
        self.retrieved.append((user_id, query))
        return list(self.records)

    def persist(self, user_id, session_id, messages, metadata=None, extract=True):
        self.persisted.append((user_id, session_id, messages))
        self.extract_flags = getattr(self, "extract_flags", []) + [extract]
        return self.persist_ok

    def recent_turns(self, user_id, session_id, max_turns):
        self.history_calls.append((user_id, session_id, max_turns))
        return list(self.history)

    def remember(self, user_id, text, *, category, sensitivity="normal"):
        self.remembered.append((user_id, text, category))
        return True

    def forget(self, user_id, record_id):
        self.forgotten.append((user_id, record_id))
        return True


class FakeAgent:
    """Replies with ``reply``; first calls the named tools with the given args."""

    def __init__(self, reply="Hello!", raises=False, tool_calls=None):
        self.reply = reply
        self.raises = raises
        self.tool_calls = tool_calls or []
        self.chat_calls = []
        self.reminder_calls = []
        self.tool_results = []

    def chat(self, *, system_prompt, history, message, images=None, tools=None):
        self.chat_calls.append(
            {"system_prompt": system_prompt, "history": history, "message": message,
             "images": images, "tools": [t.tool_name for t in tools or []]}
        )
        if self.raises:
            raise RuntimeError("model down")
        by_name = {t.tool_name: t for t in tools or []}
        for name, kwargs in self.tool_calls:
            self.tool_results.append(by_name[name](**kwargs))
        return self.reply

    def compose_reminder(self, *, system_prompt, message):
        self.reminder_calls.append(message)
        return self.reply


class FakeScheduler:
    timezone_name = "America/Los_Angeles"

    def __init__(self, reminders=None):
        self.created = []
        self.deleted = []
        self.reminders = reminders or []

    def create_schedule(self, *, user_id, schedule_expression, task):
        self.created.append((user_id, schedule_expression, task))
        return True

    def list_reminders(self, user_id):
        return [r for r in self.reminders if r.name.startswith(f"gp-{user_id}-")]

    def delete_reminder(self, user_id, name):
        if not name.startswith(f"gp-{user_id}-"):
            return False
        self.deleted.append(name)
        return True


def _runtime(memory=None, agent=None, scheduler=None):
    return AgentRuntime(
        memory=memory or FakeMemory(),
        agent=agent or FakeAgent(),
        base_persona="PERSONA",
        model_id="model-x",
        scheduler=scheduler,
    )


def _future_at(days=1):
    day = datetime.now(PACIFIC).date().toordinal() + days
    return f"at({datetime.fromordinal(day).strftime('%Y-%m-%d')}T09:00:00)"


def test_full_turn_retrieves_loads_history_and_persists_raw_message():
    history = [{"role": "user", "content": [{"text": "hi"}]},
               {"role": "assistant", "content": [{"text": "hello"}]}]
    memory = FakeMemory([MemoryContextRecord("Has a dog named Rex", Confidence.EXPLICIT)], history=history)
    agent = FakeAgent()
    out = _runtime(memory, agent).handle_invocation(
        {"user_id": "owner", "session_id": "s1", "message": "What's my dog's name?"}
    )
    assert out["ok"] and out["text"] == "Hello!"
    assert memory.retrieved == [("owner", "What's my dog's name?")]
    assert memory.history_calls == [("owner", "s1", 10)]
    call = agent.chat_calls[0]
    assert call["history"] == history
    assert call["system_prompt"].startswith("PERSONA") and "Has a dog named Rex" in call["system_prompt"]
    assert call["message"].startswith("What's my dog's name?")
    assert "America/Los_Angeles" in call["message"]
    assert set(call["tools"]) == {"schedule_reminder", "list_reminders", "cancel_reminder",
                                  "remember", "search_memories", "forget_memory", "vault_items"}
    # The original message (without the time context) is what gets persisted.
    _, session, messages = memory.persisted[0]
    assert session == "s1"
    assert messages[0] == {"role": "USER", "content": "What's my dog's name?"}
    assert out["metadata"]["memory_records_retrieved"] == 1


def test_now_hint_is_local_time():
    hint = now_hint(datetime(2026, 12, 14, 13, 5, tzinfo=PACIFIC))
    assert "Monday, December 14, 2026, 1:05 PM PST" in hint and "America/Los_Angeles" in hint


def test_images_are_passed_through_and_empty_message_uses_default_query():
    memory, agent = FakeMemory(), FakeAgent()
    images = [{"data": "aGk=", "media_type": "image/png"}]
    _runtime(memory, agent).handle_invocation({"user_id": "owner", "images": images})
    assert agent.chat_calls[0]["images"] == images
    assert memory.retrieved[0][1]  # non-empty fallback query


def test_session_id_generated_when_missing():
    out = _runtime().handle_invocation({"user_id": "owner", "message": "hi"})
    assert len(out["metadata"]["session_id"]) >= 16


@pytest.mark.parametrize("payload", [{}, {"user_id": ""}, {"user_id": "   "}, {"user_id": 5}])
def test_missing_user_id_is_rejected(payload):
    out = _runtime().handle_invocation(payload)
    assert out == {"ok": False, "error": "INVALID_USER_ID", "message": "A non-empty user_id is required."}


@pytest.mark.parametrize("bad", ["../etc", "a/b", "a b", "x" * 65, "owner\x00"])
def test_unsafe_user_id_is_rejected(bad):
    assert _runtime().handle_invocation({"user_id": bad})["error"] == "INVALID_USER_ID"


def test_identity_helpers(tmp_path):
    assert is_valid_user_id("owner") and is_valid_user_id("u_1-A")
    assert not is_valid_user_id("../x") and not is_valid_user_id("")
    assert resolve_within(str(tmp_path), "owner").endswith("owner")
    with pytest.raises(ValueError):
        resolve_within(str(tmp_path), "..", "escape")


def test_agent_failure_returns_agent_error_and_does_not_persist():
    memory = FakeMemory()
    out = _runtime(memory, FakeAgent(raises=True)).handle_invocation({"user_id": "owner", "message": "hi"})
    assert out["error"] == "AGENT_ERROR"
    assert memory.persisted == []


def test_persist_failure_still_returns_reply():
    out = _runtime(FakeMemory(persist_ok=False)).handle_invocation({"user_id": "owner", "message": "hi"})
    assert out["ok"] and out["metadata"]["transcript_persisted"] is False


def test_requested_reminder_is_scheduled_in_local_time():
    scheduler = FakeScheduler()
    when = _future_at(1)
    agent = FakeAgent(reply="Done.", tool_calls=[("schedule_reminder", {"when": when, "task": "Call Maya!"})])
    out = _runtime(agent=agent, scheduler=scheduler).handle_invocation(
        {"user_id": "owner", "message": "Remind me tomorrow at 9am to call Maya"}
    )
    assert scheduler.created == [("owner", when, "call_maya")]
    assert out["metadata"]["schedules_created"] == 1
    assert "America/Los_Angeles" in agent.tool_results[0]


def test_model_cannot_schedule_a_reminder_the_user_did_not_ask_for():
    scheduler = FakeScheduler()
    agent = FakeAgent(reply="Try a lentil curry.",
                      tool_calls=[("schedule_reminder", {"when": _future_at(1), "task": "dinner"})])
    out = _runtime(agent=agent, scheduler=scheduler).handle_invocation(
        {"user_id": "owner", "message": "What should I cook for dinner tonight?"}
    )
    assert scheduler.created == [] and out["metadata"]["schedules_created"] == 0
    assert agent.tool_results[0].startswith("Not allowed")


@pytest.mark.parametrize("when", ["at(2020-01-01T09:00:00)", "at(tomorrow 9am)", "cron(0 9 * *)", "9am"])
def test_bad_or_past_times_are_rejected(when):
    scheduler = FakeScheduler()
    agent = FakeAgent(tool_calls=[("schedule_reminder", {"when": when, "task": "x"})])
    _runtime(agent=agent, scheduler=scheduler).handle_invocation({"user_id": "owner", "message": "remind me"})
    assert scheduler.created == [] and agent.tool_results[0].startswith("Invalid time")


def test_list_and_cancel_only_touch_this_users_reminders():
    scheduler = FakeScheduler([Reminder("gp-owner-water-abc123", "water", "cron(0 9 * * ? *)", "America/Los_Angeles"),
                               Reminder("gp-other-water-def456", "water", "cron(0 9 * * ? *)", "America/Los_Angeles")])
    agent = FakeAgent(tool_calls=[("list_reminders", {}),
                                  ("cancel_reminder", {"reminder_id": "gp-other-water-def456"}),
                                  ("cancel_reminder", {"reminder_id": "gp-owner-water-abc123"})])
    _runtime(agent=agent, scheduler=scheduler).handle_invocation(
        {"user_id": "owner", "message": "cancel my water reminder"}
    )
    assert "gp-other" not in agent.tool_results[0]
    assert agent.tool_results[1].startswith("No such reminder")
    assert scheduler.deleted == ["gp-owner-water-abc123"]


def test_remember_needs_the_users_request_and_refuses_id_numbers():
    memory = FakeMemory()
    agent = FakeAgent(tool_calls=[("remember", {"fact": "The user likes jazz.", "category": "preference"})])
    _runtime(memory, agent).handle_invocation({"user_id": "owner", "message": "I like jazz"})
    assert memory.remembered == [] and agent.tool_results[0].startswith("Not allowed")

    agent = FakeAgent(tool_calls=[("remember", {"fact": "The user likes jazz.", "category": "music?"}),
                                  ("remember", {"fact": "The user's SSN is 123-45-6789.", "category": "other"}),
                                  ("remember", {"fact": "Card 4111 1111 1111 1111", "category": "other"})])
    out = _runtime(memory, agent).handle_invocation({"user_id": "owner", "message": "please remember I like jazz"})
    assert memory.remembered == [("owner", "The user likes jazz.", "other")]
    assert all(r.startswith("Refused") for r in agent.tool_results[1:])
    assert out["metadata"]["tool_actions"] == ["remember"]


def test_forget_needs_the_users_request():
    memory = FakeMemory([MemoryContextRecord("Sister Maya lives in Denver", Confidence.EXPLICIT, record_id="mem-1")])
    calls = [("search_memories", {"query": "sister"}), ("forget_memory", {"memory_ids": ["mem-1", "mem-2"]})]
    agent = FakeAgent(tool_calls=calls)
    _runtime(memory, agent).handle_invocation({"user_id": "owner", "message": "where does Maya live?"})
    assert "id=mem-1" in agent.tool_results[0] and memory.forgotten == []

    agent = FakeAgent(tool_calls=calls)
    out = _runtime(memory, agent).handle_invocation({"user_id": "owner", "message": "forget where my sister lives"})
    assert memory.forgotten == [("owner", "mem-1"), ("owner", "mem-2")]
    assert agent.tool_results[1] == "Forgotten: 2 memories."
    # Not persisted, so extraction can't re-learn the forgotten fact.
    assert out["metadata"]["transcript_persisted"] is False and len(memory.persisted) == 1


def test_cron_turn_composes_reminder_and_is_not_persisted():
    memory, agent = FakeMemory(), FakeAgent(reply="Time to call mom!")
    out = _runtime(memory, agent).handle_invocation(
        {"user_id": "owner", "invocation_type": "cron", "task_type": "call_mom",
         "images": [{"data": "x", "media_type": "image/png"}]}
    )
    assert out["text"] == "Time to call mom!"
    assert out["metadata"]["transcript_persisted"] is False
    assert memory.persisted == [] and agent.chat_calls == [] and memory.history_calls == []
    assert '"call mom"' in agent.reminder_calls[0]


def test_cron_nothing_due_yields_empty_text():
    out = _runtime(agent=FakeAgent(reply="NOTHING_DUE")).handle_invocation(
        {"user_id": "owner", "invocation_type": "cron"}
    )
    assert out["ok"] and out["text"] == "" and out["metadata"]["delivered"] is False


class FakeVault:
    def __init__(self, ok=True):
        self.ok = ok
        self.stored = []

    def store(self, user_id, findings):
        self.stored.extend((user_id, f.kind, f.value) for f in findings)
        return [f.kind for f in findings] if self.ok else None

    def call(self, op, user_id, **fields):
        return {"ok": True, "items": [{"label": "ssn", "kind": "ssn", "masked": "••••"}], "has_pin": False}


def _vault_runtime(memory, agent, vault):
    return AgentRuntime(memory=memory, agent=agent, base_persona="P", model_id="m", vault=vault)


def test_ssn_never_reaches_model_memory_or_reply():
    memory, vault = FakeMemory(), FakeVault()
    agent = FakeAgent(reply="Got it, your SSN 123-45-6789 is safe.", tool_calls=[("vault_items", {})])
    out = _vault_runtime(memory, agent, vault).handle_invocation(
        {"user_id": "owner", "message": "My SSN is 123-45-6789, remember it"})
    sent = agent.chat_calls[0]["message"]
    assert "123-45-6789" not in sent and "⟦vault:ssn⟧" in sent and "[Privacy:" in sent
    assert memory.retrieved[0][1] == "My SSN is ⟦vault:ssn⟧, remember it"
    assert "123-45-6789" not in str(memory.persisted) and "123-45-6789" not in out["text"]
    assert out["text"] == "Got it, your SSN ⟦vault:ssn⟧ is safe."
    assert vault.stored == [("owner", "ssn", "123-45-6789")] * 2
    assert "⟦vault:ssn⟧ (ssn, ••••)" in agent.tool_results[0]
    assert out["metadata"]["redactions"] == 2


def test_vault_down_still_masks():
    memory = FakeMemory()
    agent = FakeAgent()
    _vault_runtime(memory, agent, FakeVault(ok=False)).handle_invocation(
        {"user_id": "owner", "message": "card 4111 1111 1111 1111"})
    assert "⟦redacted:card⟧" in agent.chat_calls[0]["message"]
    assert "4111" not in str(memory.persisted)


def test_relay_redactions_are_passed_to_the_model():
    agent = FakeAgent()
    _vault_runtime(FakeMemory(), agent, FakeVault()).handle_invocation({
        "user_id": "owner", "message": "my ssn is ⟦vault:ssn⟧",
        "redactions": [{"label": "ssn", "kind": "ssn", "stored": True}, {"label": "../x", "kind": "ssn"}]})
    assert agent.chat_calls[0]["message"].count("⟦vault:ssn⟧") == 2  # in text and in the note


def test_cron_text_is_redacted():
    out = _vault_runtime(FakeMemory(), FakeAgent(reply="Pay card 4111111111111111 today"), FakeVault()).handle_invocation(
        {"user_id": "owner", "invocation_type": "cron", "task_type": "pay"})
    assert out["text"] == "Pay card ⟦vault:card⟧ today"
