"""Tests for gp_agent.runtime (per-turn orchestration) with injected fakes."""

from __future__ import annotations

import pytest

from gp_agent.identity import is_valid_user_id, resolve_within
from gp_agent.memory import Confidence, MemoryContextRecord
from gp_agent.runtime import AgentRuntime


class FakeMemory:
    def __init__(self, records=None, persist_ok=True):
        self.records = records or []
        self.persist_ok = persist_ok
        self.retrieved = []
        self.persisted = []

    def retrieve(self, user_id, query, **kwargs):
        self.retrieved.append((user_id, query))
        return list(self.records)

    def persist(self, user_id, session_id, messages, metadata=None):
        self.persisted.append((user_id, session_id, messages))
        return self.persist_ok


class FakeAgent:
    def __init__(self, reply="Hello!", raises=False, extracted=None):
        self.reply = reply
        self.raises = raises
        self.extracted = extracted or []
        self.process_calls = []
        self.reminder_calls = []

    def process(self, *, system_prompt, message, images=None):
        self.process_calls.append({"system_prompt": system_prompt, "message": message, "images": images})
        if self.raises:
            raise RuntimeError("model down")
        return self.reply

    def compose_reminder(self, *, system_prompt, message):
        self.reminder_calls.append(message)
        return self.reply

    def extract_schedule_directives(self, *, user_message, assistant_reply, now_iso):
        return list(self.extracted)


class FakeScheduler:
    def __init__(self):
        self.created = []

    def create_schedule(self, *, user_id, schedule_expression, task, description=None):
        self.created.append((user_id, schedule_expression, task))
        return True


def _runtime(memory=None, agent=None, scheduler=None):
    return AgentRuntime(
        memory=memory or FakeMemory(),
        agent=agent or FakeAgent(),
        base_persona="PERSONA",
        model_id="model-x",
        scheduler=scheduler,
    )


def test_full_turn_retrieves_processes_and_persists():
    memory = FakeMemory([MemoryContextRecord("Has a dog named Rex", Confidence.EXPLICIT)])
    agent = FakeAgent()
    out = _runtime(memory, agent).handle_invocation(
        {"user_id": "owner", "session_id": "s1", "message": "What's my dog's name?"}
    )
    assert out["ok"] and out["text"] == "Hello!"
    assert memory.retrieved == [("owner", "What's my dog's name?")]
    prompt = agent.process_calls[0]["system_prompt"]
    assert prompt.startswith("PERSONA") and "Has a dog named Rex" in prompt
    assert agent.process_calls[0]["message"].startswith("What's my dog's name?")
    assert "current date and time" in agent.process_calls[0]["message"]
    # The original message (without the time hint) is what gets persisted.
    _, session, messages = memory.persisted[0]
    assert session == "s1"
    assert messages[0] == {"role": "USER", "content": "What's my dog's name?"}
    assert out["metadata"]["memory_records_retrieved"] == 1


def test_images_are_passed_through_and_empty_message_uses_default_query():
    memory, agent = FakeMemory(), FakeAgent()
    images = [{"data": "aGk=", "media_type": "image/png"}]
    _runtime(memory, agent).handle_invocation({"user_id": "owner", "images": images})
    assert agent.process_calls[0]["images"] == images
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


def test_schedule_directive_creates_reminder_and_is_stripped():
    scheduler = FakeScheduler()
    agent = FakeAgent(reply='Will do.\n[[SCHEDULE expr="rate(1 days)" task="stretch"]]')
    out = _runtime(agent=agent, scheduler=scheduler).handle_invocation(
        {"user_id": "owner", "message": "remind me daily to stretch"}
    )
    assert out["text"] == "Will do."
    assert scheduler.created == [("owner", "rate(1 days)", "stretch")]


def test_extraction_fallback_runs_only_with_scheduling_intent():
    scheduler = FakeScheduler()
    agent = FakeAgent(reply="Sure.", extracted=[{"expr": "rate(1 days)", "task": "water"}])
    rt = _runtime(agent=agent, scheduler=scheduler)
    rt.handle_invocation({"user_id": "owner", "message": "what's 2+2"})
    assert scheduler.created == []
    rt.handle_invocation({"user_id": "owner", "message": "remind me every day"})
    assert scheduler.created == [("owner", "rate(1 days)", "water")]


def test_cron_turn_composes_reminder_and_is_not_persisted():
    memory, agent = FakeMemory(), FakeAgent(reply="Time to call mom!")
    out = _runtime(memory, agent).handle_invocation(
        {"user_id": "owner", "invocation_type": "cron", "task_type": "call_mom",
         "images": [{"data": "x", "media_type": "image/png"}]}
    )
    assert out["text"] == "Time to call mom!"
    assert out["metadata"]["transcript_persisted"] is False
    assert memory.persisted == [] and agent.process_calls == []
    assert '"call mom"' in agent.reminder_calls[0]


def test_cron_nothing_due_yields_empty_text():
    out = _runtime(agent=FakeAgent(reply="NOTHING_DUE")).handle_invocation(
        {"user_id": "owner", "invocation_type": "cron"}
    )
    assert out["ok"] and out["text"] == "" and out["metadata"]["delivered"] is False


def test_model_cannot_schedule_a_reminder_the_user_did_not_ask_for():
    scheduler = FakeScheduler()
    agent = FakeAgent(
        reply='Try a lentil curry.\n[[SCHEDULE expr="at(2026-12-14T21:00:00)" task="dinner"]]',
        extracted=[{"expr": "rate(1 days)", "task": "dinner"}],
    )
    out = _runtime(agent=agent, scheduler=scheduler).handle_invocation(
        {"user_id": "owner", "message": "What should I cook for dinner tonight?"}
    )
    assert out["text"] == "Try a lentil curry."  # tag stripped
    assert scheduler.created == [] and out["metadata"]["schedules_created"] == 0


def test_reply_promising_a_reminder_does_not_trigger_extraction_alone():
    scheduler = FakeScheduler()
    agent = FakeAgent(reply="I'll remind you daily!", extracted=[{"expr": "rate(1 days)", "task": "x"}])
    _runtime(agent=agent, scheduler=scheduler).handle_invocation({"user_id": "owner", "message": "thanks"})
    assert scheduler.created == []
