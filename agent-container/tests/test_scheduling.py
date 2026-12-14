"""Tests for gp_agent.scheduling."""

from __future__ import annotations

import json
from datetime import datetime, timezone

import pytest

from gp_agent.config import (
    CRON_INVOKER_FUNCTION_ARN_ENV,
    CRON_SCHEDULER_GROUP_ENV,
    CRON_SCHEDULER_ROLE_ARN_ENV,
)
from gp_agent.scheduling import (
    MAX_SCHEDULE_NAME_LENGTH,
    NOTHING_DUE_SENTINEL,
    SWEEP_TASK_TYPE,
    ReminderScheduler,
    build_create_schedule_kwargs,
    build_cron_nudge_prompt,
    derive_schedule_name,
    has_scheduling_intent,
    interpret_cron_response,
    is_valid_schedule_expression,
    parse_extracted_schedules,
    parse_schedule_directives,
)

NOW = datetime(2026, 12, 14, 12, 0, 0, tzinfo=timezone.utc)


def test_schedule_name_is_deterministic_valid_and_bounded():
    name = derive_schedule_name("owner", "call mom!")
    assert name == derive_schedule_name("owner", "call mom!")
    assert name.startswith("gp-owner-")
    assert all(c.isalnum() or c in "-_." for c in name)
    assert len(derive_schedule_name("u" * 60, "t" * 60)) <= MAX_SCHEDULE_NAME_LENGTH


def test_create_schedule_kwargs_payload_targets_cron_lambda():
    kwargs = build_create_schedule_kwargs(
        user_id="owner",
        schedule_expression="cron(0 9 ? * SUN *)",
        task="pay_rent",
        group_name="g",
        invoker_arn="arn:lambda",
        role_arn="arn:role",
    )
    assert kwargs["GroupName"] == "g"
    assert kwargs["ActionAfterCompletion"] == "DELETE"
    assert kwargs["Target"]["Arn"] == "arn:lambda"
    assert json.loads(kwargs["Target"]["Input"]) == {"user_ids": ["owner"], "task_type": "pay_rent"}
    assert "Description" not in kwargs


@pytest.mark.parametrize(
    "expr,ok",
    [("at(2026-12-15T09:00:00)", True), ("rate(1 days)", True), ("cron(0 9 * * ? *)", True),
     ("tomorrow", False), ("cron(0 9", False), ("", False)],
)
def test_is_valid_schedule_expression(expr, ok):
    assert is_valid_schedule_expression(expr) is ok


def test_parse_schedule_directives_strips_tags_and_drops_invalid():
    text = (
        'Sure, I will remind you.\n[[SCHEDULE expr="cron(0 9 ? * SUN *)" task="pay_rent"]]\n'
        '[[SCHEDULE expr="whenever" task="bad"]]'
    )
    cleaned, directives = parse_schedule_directives(text)
    assert cleaned == "Sure, I will remind you."
    assert directives == [{"expr": "cron(0 9 ? * SUN *)", "task": "pay_rent"}]


def test_parse_extracted_schedules_tolerates_prose_and_drops_past():
    raw = (
        'Here you go: {"schedules": [{"expr": "at(2026-12-14T13:00:00)", "task": "call"},'
        '{"expr": "at(2026-12-14T11:00:00)", "task": "past"}, {"expr": "rate(1 days)"}]}'
    )
    assert parse_extracted_schedules(raw, now=NOW) == [
        {"expr": "at(2026-12-14T13:00:00)", "task": "call"},
        {"expr": "rate(1 days)", "task": "reminder"},
    ]
    assert parse_extracted_schedules("not json") == []


def test_has_scheduling_intent():
    assert has_scheduling_intent("Remind me tomorrow")
    assert not has_scheduling_intent("What's the capital of France?")


def test_cron_prompts_and_response_interpretation():
    assert NOTHING_DUE_SENTINEL in build_cron_nudge_prompt(SWEEP_TASK_TYPE)
    explicit = build_cron_nudge_prompt("call_mom")
    assert '"call mom"' in explicit and "Always write the reminder" in explicit
    assert build_cron_nudge_prompt("") == build_cron_nudge_prompt(SWEEP_TASK_TYPE)
    assert interpret_cron_response(" NOTHING_DUE. ") == ""
    assert interpret_cron_response("  ") == ""
    assert interpret_cron_response(" Call mom! ") == "Call mom!"


def test_scheduler_from_env(monkeypatch):
    for name in (CRON_SCHEDULER_GROUP_ENV, CRON_INVOKER_FUNCTION_ARN_ENV, CRON_SCHEDULER_ROLE_ARN_ENV):
        monkeypatch.delenv(name, raising=False)
    assert ReminderScheduler.from_env() is None
    monkeypatch.setenv(CRON_SCHEDULER_GROUP_ENV, "g")
    monkeypatch.setenv(CRON_INVOKER_FUNCTION_ARN_ENV, "arn:l")
    monkeypatch.setenv(CRON_SCHEDULER_ROLE_ARN_ENV, "arn:r")
    assert isinstance(ReminderScheduler.from_env(), ReminderScheduler)


class _SchedClient:
    def __init__(self, fail=False):
        self.calls = []
        self.fail = fail

    def create_schedule(self, **kwargs):
        self.calls.append(kwargs)
        if self.fail:
            raise RuntimeError("boom")


def test_scheduler_create_schedule_success_and_failure():
    client = _SchedClient()
    sched = ReminderScheduler(group_name="g", invoker_arn="l", role_arn="r", client=client)
    assert sched.create_schedule(user_id="owner", schedule_expression="rate(1 days)", task="t")
    assert client.calls[0]["Name"] == "gp-owner-t"
    failing = ReminderScheduler(
        group_name="g", invoker_arn="l", role_arn="r", client=_SchedClient(fail=True)
    )
    assert failing.create_schedule(user_id="o", schedule_expression="rate(1 days)", task="t") is False


def test_parse_schedule_directives_removes_empty_fences_left_by_tags():
    for wrapped in ('`[[SCHEDULE expr="rate(1 days)" task="x"]]`',
                    '```\n[[SCHEDULE expr="rate(1 days)" task="x"]]\n```',
                    '``[[SCHEDULE expr="rate(1 days)" task="x"]]``'):
        cleaned, directives = parse_schedule_directives(f"Got it.\n\n{wrapped}\n\nSee you then!")
        assert cleaned == "Got it.\n\nSee you then!", repr(cleaned)
        assert len(directives) == 1
