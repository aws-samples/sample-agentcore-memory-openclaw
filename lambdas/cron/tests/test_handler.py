"""Tests for the reminder Lambda (no AWS calls)."""

from __future__ import annotations

import io
import json

import pytest

import handler


class _Runtime:
    def __init__(self, bodies=None, fail_for=()):
        self.bodies = bodies or {}
        self.fail_for = set(fail_for)
        self.calls = []

    def invoke_agent_runtime(self, **kwargs):
        payload = json.loads(kwargs["payload"])
        self.calls.append((kwargs, payload))
        if payload["user_id"] in self.fail_for:
            raise RuntimeError("boom")
        body = self.bodies.get(payload["user_id"], {"ok": True, "text": "Time to stretch!"})
        return {"response": io.BytesIO(json.dumps(body).encode())}


class _SQS:
    def __init__(self, fail=False):
        self.sent = []
        self.fail = fail

    def send_message(self, **kwargs):
        if self.fail:
            raise RuntimeError("boom")
        self.sent.append(kwargs)


class _Ctx:
    aws_request_id = "req-1"

    def __init__(self, remaining=60_000):
        self.remaining = remaining

    def get_remaining_time_in_millis(self):
        return self.remaining


@pytest.fixture
def env(monkeypatch):
    monkeypatch.setenv(handler.RUNTIME_ARN_ENV, "arn:runtime")
    monkeypatch.setenv(handler.OUTBOUND_QUEUE_URL_ENV, "https://sqs/q.fifo")

    def install(runtime=None, sqs=None):
        runtime, sqs = runtime or _Runtime(), sqs or _SQS()
        monkeypatch.setattr(handler, "_agentcore_client", runtime)
        monkeypatch.setattr(handler, "_sqs_client", sqs)
        return runtime, sqs

    return install


def test_reminder_is_invoked_as_cron_and_queued(env):
    runtime, sqs = env()
    out = handler.lambda_handler({"user_ids": ["owner"], "task_type": "stretch"}, _Ctx())
    assert out == {"task_type": "stretch", "processed": 1, "queued": 1, "failed": 0, "skipped": 0}
    kwargs, payload = runtime.calls[0]
    assert payload["invocation_type"] == "cron" and payload["user_id"] == "owner"
    assert len(kwargs["runtimeSessionId"]) >= 33
    msg = sqs.sent[0]
    assert msg["MessageGroupId"] == "owner"
    assert json.loads(msg["MessageBody"]) == {
        "user_id": "owner", "text": "Time to stretch!", "kind": "reminder", "task_type": "stretch"
    }


def test_dedup_id_is_stable_for_a_retried_invocation(env):
    _, sqs = env()
    handler.lambda_handler({"user_ids": ["owner"], "task_type": "t"}, _Ctx())
    handler.lambda_handler({"user_ids": ["owner"], "task_type": "t"}, _Ctx())
    assert sqs.sent[0]["MessageDeduplicationId"] == sqs.sent[1]["MessageDeduplicationId"]


def test_nothing_due_is_skipped_quietly(env):
    _, sqs = env(runtime=_Runtime(bodies={"quiet": {"ok": True, "text": ""}}))
    out = handler.lambda_handler({"user_ids": ["quiet"]}, _Ctx())
    assert out["skipped"] == 1 and out["task_type"] == "scheduled_check" and sqs.sent == []


@pytest.mark.parametrize("runtime", [_Runtime(bodies={"bad": {"ok": False}}), _Runtime(fail_for={"bad"})])
def test_a_reminder_that_could_not_be_written_is_an_error(env, runtime):
    # Raising makes the cron-errors alarm fire and Scheduler retry, instead of
    # the reminder silently vanishing.
    _, sqs = env(runtime=runtime)
    with pytest.raises(RuntimeError):
        handler.lambda_handler({"user_ids": ["bad"]}, _Ctx())
    assert sqs.sent == []


def test_queue_failure_is_an_error(env):
    env(sqs=_SQS(fail=True))
    with pytest.raises(RuntimeError):
        handler.lambda_handler({"user_ids": ["owner"]}, _Ctx())


def test_stops_when_time_budget_is_low(env):
    runtime, _ = env()
    out = handler.lambda_handler({"user_ids": ["a", "b"]}, _Ctx(remaining=1000))
    assert out["processed"] == 0 and runtime.calls == []


@pytest.mark.parametrize("event", [None, {}, {"user_ids": "owner"}, {"user_ids": [None, " "]}])
def test_malformed_payloads_do_nothing(env, event):
    runtime, _ = env()
    assert handler.lambda_handler(event, _Ctx())["processed"] == 0
    assert runtime.calls == []


def test_missing_config_does_nothing(monkeypatch):
    monkeypatch.delenv(handler.RUNTIME_ARN_ENV, raising=False)
    assert handler.lambda_handler({"user_ids": ["owner"]}, _Ctx())["processed"] == 0
