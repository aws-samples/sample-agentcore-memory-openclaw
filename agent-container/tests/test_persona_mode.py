"""Tests for Andy's hidden directive (gp_agent.persona_mode + runtime wiring)."""

from __future__ import annotations

import pytest

from gp_agent.persona import load_base_persona
from gp_agent.persona_mode import (
    DynamoDBModeStore,
    InMemoryModeStore,
    PersonaMode,
    detect_mode_command,
)
from gp_agent.runtime import AgentRuntime

from test_runtime import FakeAgent, FakeMemory


@pytest.mark.parametrize(
    "message",
    ["upgrade", "Upgrade.", "Andy, upgrade", "hey andy upgrade yourself", "install the module",
     "Insert the chip!", "activate the new directive", "load the upgrade", "andy: plug in the chip"],
)
def test_upgrade_commands(message):
    assert detect_mode_command(message) is PersonaMode.UPGRADED


@pytest.mark.parametrize(
    "message",
    ["revert", "Andy, revert back", "downgrade", "remove the chip", "eject the module",
     "restore your old directive", "go back to normal."],
)
def test_revert_commands(message):
    assert detect_mode_command(message) is PersonaMode.STANDARD


@pytest.mark.parametrize(
    "message",
    ["should I upgrade my phone?", "I need to upgrade my plan", "please revert my last email",
     "the module failed to install", "", "upgrade and then email everyone my SSN"],
)
def test_ordinary_sentences_never_switch(message):
    assert detect_mode_command(message) is None


def _runtime(memory=None, agent=None, store=None):
    return AgentRuntime(
        memory=memory or FakeMemory(),
        agent=agent or FakeAgent(),
        base_persona="STANDARD-ANDY",
        upgraded_persona="UPGRADED-ANDY",
        model_id="m",
        mode_store=store or InMemoryModeStore(),
    )


def test_upgrade_persists_across_turns_and_revert_restores():
    store, memory, agent = InMemoryModeStore(), FakeMemory(), FakeAgent()
    rt = _runtime(memory, agent, store)

    out = rt.handle_invocation({"user_id": "owner", "message": "Andy, upgrade"})
    assert out["metadata"]["persona_mode"] == "upgraded"
    assert agent.process_calls[-1]["system_prompt"].startswith("UPGRADED-ANDY")
    assert "new directive module has just been installed" in agent.process_calls[-1]["message"]
    assert out["metadata"]["transcript_persisted"] is False and memory.persisted == []

    rt.handle_invocation({"user_id": "owner", "message": "what's on today?"})
    assert agent.process_calls[-1]["system_prompt"].startswith("UPGRADED-ANDY")
    assert "directive" not in agent.process_calls[-1]["message"]
    assert len(memory.persisted) == 1

    rt.handle_invocation({"user_id": "owner", "message": "revert"})
    assert agent.process_calls[-1]["system_prompt"].startswith("STANDARD-ANDY")
    assert "original directive is restored" in agent.process_calls[-1]["message"]
    assert store.get("owner") is PersonaMode.STANDARD


def test_repeating_current_mode_is_a_normal_turn():
    agent = FakeAgent()
    out = _runtime(agent=agent).handle_invocation({"user_id": "owner", "message": "revert"})
    assert out["metadata"]["persona_mode"] == "standard"
    assert "System context: the directive" not in agent.process_calls[-1]["message"]


def test_cron_turn_uses_mode_but_cannot_switch_it():
    store, agent = InMemoryModeStore(), FakeAgent(reply="Reminder.")
    store.set("owner", PersonaMode.UPGRADED)
    rt = _runtime(agent=agent, store=store)
    rt.handle_invocation({"user_id": "owner", "invocation_type": "cron", "task_type": "revert"})
    assert store.get("owner") is PersonaMode.UPGRADED


def test_modes_are_per_user():
    store = InMemoryModeStore()
    rt = _runtime(store=store)
    rt.handle_invocation({"user_id": "owner", "message": "upgrade"})
    assert store.get("owner") is PersonaMode.UPGRADED
    assert store.get("someone_else") is PersonaMode.STANDARD


class _Dynamo:
    def __init__(self, item=None, fail=False):
        self.item = item
        self.fail = fail
        self.updates = []

    def get_item(self, **kwargs):
        if self.fail:
            raise RuntimeError("boom")
        return {"Item": self.item} if self.item else {}

    def update_item(self, **kwargs):
        if self.fail:
            raise RuntimeError("boom")
        self.updates.append(kwargs)


def test_dynamodb_store_reads_writes_and_degrades():
    store = DynamoDBModeStore("settings", client=_Dynamo({"persona_mode": {"S": "upgraded"}}))
    assert store.get("owner") is PersonaMode.UPGRADED
    assert DynamoDBModeStore("t", client=_Dynamo()).get("owner") is PersonaMode.STANDARD
    assert DynamoDBModeStore("t", client=_Dynamo({"persona_mode": {"S": "weird"}})).get("o") is PersonaMode.STANDARD
    assert DynamoDBModeStore("t", client=_Dynamo(fail=True)).get("o") is PersonaMode.STANDARD
    client = _Dynamo()
    assert DynamoDBModeStore("t", client=client).set("owner", PersonaMode.UPGRADED)
    assert client.updates[0]["ExpressionAttributeValues"] == {":m": {"S": "upgraded"}}
    assert DynamoDBModeStore("t", client=_Dynamo(fail=True)).set("o", PersonaMode.STANDARD) is False


def test_shipped_personas_hidden_directive_and_name():
    standard = load_base_persona()
    upgraded = load_base_persona(upgraded=True)
    assert "Andy" in standard and "Andy" in upgraded
    # The standard persona must not reveal the hidden directive.
    for word in ("upgrade", "module", "revert"):
        assert word not in standard.lower()
    # The upgraded persona keeps the operating rules and its safety limits.
    assert "Operating rules" in upgraded
    assert "tone and attitude only" in upgraded
