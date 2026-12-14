"""Tests for gp_agent.scheduling."""

from __future__ import annotations

import json
from datetime import datetime
from zoneinfo import ZoneInfo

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
    interpret_cron_response,
    is_valid_schedule_expression,
    task_from_schedule_name,
    validate_schedule_expression,
)

NOW = datetime(2026, 12, 14, 12, 0, 0, tzinfo=ZoneInfo("America/Los_Angeles"))


def test_schedule_name_is_deterministic_valid_and_bounded():
    name = derive_schedule_name("owner", "call_mom", "at(2026-12-15T09:00:00)")
    assert name == derive_schedule_name("owner", "call_mom", "at(2026-12-15T09:00:00)")
    assert name != derive_schedule_name("owner", "call_mom", "at(2026-12-16T09:00:00)")
    assert name.startswith("gp-owner-call_mom-")
    assert task_from_schedule_name("owner", name) == "call_mom"
    assert all(c.isalnum() or c in "-_." for c in name)
    long_name = derive_schedule_name("u" * 60, "t" * 60, "rate(1 days)")
    assert len(long_name) <= MAX_SCHEDULE_NAME_LENGTH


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
    assert kwargs["ScheduleExpressionTimezone"] == "America/Los_Angeles"


@pytest.mark.parametrize(
    "expr,ok",
    [("at(2026-12-15T09:00:00)", True), ("rate(1 days)", True), ("cron(0 9 * * ? *)", True),
     ("tomorrow", False), ("cron(0 9", False), ("", False)],
)
def test_is_valid_schedule_expression(expr, ok):
    assert is_valid_schedule_expression(expr) is ok


@pytest.mark.parametrize(
    "expr,error",
    [("at(2026-12-14T12:30:00)", None), ("at(2026-12-14T11:59:00)", "past"),
     ("at(2026-12-14 12:30)", "YYYY"), ("cron(0 9 ? * MON-FRI *)", None), ("cron(0 9 * *)", "six"),
     ("rate(1 days)", None), ("tomorrow", "Use")],
)
def test_validate_schedule_expression_uses_local_now(expr, error):
    result = validate_schedule_expression(expr, now=NOW)
    assert (result is None) if error is None else (error in result)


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
    def __init__(self, fail=None):
        self.calls = []
        self.deleted = []
        self.fail = fail

    def create_schedule(self, **kwargs):
        self.calls.append(kwargs)
        if self.fail:
            raise self.fail

    def list_schedules(self, **kwargs):
        assert kwargs["NamePrefix"] == "gp-owner-"
        return {"Schedules": [{"Name": "gp-owner-call_mom-abc123"}]}

    def get_schedule(self, **kwargs):
        return {"ScheduleExpression": "at(2026-12-15T09:00:00)", "ScheduleExpressionTimezone": "America/Los_Angeles"}

    def delete_schedule(self, **kwargs):
        self.deleted.append(kwargs["Name"])


class ConflictException(Exception):
    pass


def test_scheduler_create_list_delete():
    client = _SchedClient()
    sched = ReminderScheduler(group_name="g", invoker_arn="l", role_arn="r", client=client)
    assert sched.create_schedule(user_id="owner", schedule_expression="rate(1 days)", task="t")
    assert client.calls[0]["Name"].startswith("gp-owner-t-")
    [reminder] = sched.list_reminders("owner")
    assert reminder.task == "call_mom" and reminder.timezone == "America/Los_Angeles"
    assert sched.delete_reminder("owner", "gp-owner-call_mom-abc123")
    assert not sched.delete_reminder("owner", "gp-other-x-abc123")  # other user's schedule
    assert client.deleted == ["gp-owner-call_mom-abc123"]


def test_scheduler_create_failure_and_duplicate():
    failing = ReminderScheduler(group_name="g", invoker_arn="l", role_arn="r", client=_SchedClient(RuntimeError()))
    assert failing.create_schedule(user_id="o", schedule_expression="rate(1 days)", task="t") is False
    dup = ReminderScheduler(group_name="g", invoker_arn="l", role_arn="r", client=_SchedClient(ConflictException()))
    assert dup.create_schedule(user_id="o", schedule_expression="rate(1 days)", task="t") is True
