import io
import json

from relay.core import Allowlist
from relay.main import Relay, ssm_allowlist_loader
from relay.signal_api import SignalApiError

OWNER = "+15551234567"


class FakeApi:
    def __init__(self):
        self.sent = []
        self.fail_send = False

    def send(self, account, recipient, text):
        if self.fail_send:
            raise SignalApiError("down")
        self.sent.append((recipient, text))

    def typing(self, *a):
        pass

    def attachment_base64(self, attachment_id):
        return "aW1n"

    def lookup(self, *a):
        pass


class FakeAgentCore:
    def __init__(self, body):
        self.body = body
        self.calls = []

    def invoke_agent_runtime(self, **kwargs):
        self.calls.append(kwargs)
        if isinstance(self.body, Exception):
            raise self.body
        return {"response": io.BytesIO(json.dumps(self.body).encode())}


class FakeSqs:
    def __init__(self, messages):
        self.messages = messages
        self.deleted = []

    def receive_message(self, **kwargs):
        return {"Messages": self.messages}

    def delete_message(self, **kwargs):
        self.deleted.append(kwargs["ReceiptHandle"])


def _relay(body=None, messages=()):
    relay = Relay(
        signal_api=FakeApi(),
        agentcore=FakeAgentCore(body if body is not None else {"ok": True, "text": "Hello from **Andy**"}),
        sqs=FakeSqs(list(messages)),
        cloudwatch=None,
        load_allowlist=lambda: Allowlist.parse(json.dumps({OWNER: "owner"})),
        runtime_arn="arn:rt",
        queue_url="q",
        stack_name="s",
        timezone_name="America/Los_Angeles",
        account="+15550000000",
    )
    relay.refresh_allowlist()
    return relay


def _event(text="hi", ts=1, **extra):
    return {"envelope": {"sourceNumber": OWNER, "dataMessage": {"message": text, "timestamp": ts, **extra}}}


def test_message_is_answered_once():
    relay = _relay()
    relay.handle_event(_event())
    relay.handle_event(_event())  # redelivered: ignored
    assert relay.api.sent == [(OWNER, "Hello from **Andy**")]
    call = relay.agentcore.calls[0]
    payload = json.loads(call["payload"])
    assert payload["user_id"] == "owner" and call["runtimeSessionId"] == payload["session_id"]


def test_images_are_forwarded():
    relay = _relay()
    relay.handle_event(_event("what's this?", attachments=[{"id": "a", "contentType": "image/png", "size": 10}]))
    assert json.loads(relay.agentcore.calls[0]["payload"])["images"] == [{"data": "aW1n", "media_type": "image/png"}]


def test_unknown_sender_gets_no_reply_and_no_invocation():
    relay = _relay()
    relay.handle_event({"envelope": {"sourceNumber": "+15559999999", "dataMessage": {"message": "hi"}}})
    assert relay.api.sent == [] and relay.agentcore.calls == []


def test_agent_failure_sends_an_apology():
    relay = _relay(body=RuntimeError("boom"))
    relay.handle_event(_event())
    assert relay.api.sent[0][1].startswith("Sorry")


def test_reminders_are_delivered_and_deleted_only_on_success():
    good = {"Body": json.dumps({"user_id": "owner", "text": "Stand up!", "kind": "reminder"}), "ReceiptHandle": "r1"}
    unknown = {"Body": json.dumps({"user_id": "ghost", "text": "x"}), "ReceiptHandle": "r2"}
    broken = {"Body": "not json", "ReceiptHandle": "r3"}
    relay = _relay(messages=[good, unknown, broken])
    relay.poll_outbound_once()
    assert relay.api.sent == [(OWNER, "Stand up!")] and relay.sqs.deleted == ["r1"]

    relay = _relay(messages=[good])
    relay.api.fail_send = True
    relay.poll_outbound_once()
    assert relay.sqs.deleted == []  # retried later, DLQ after 5 tries


def test_ssm_loader_handles_missing_parameter():
    class ParameterNotFound(Exception):
        pass

    class Ssm:
        def __init__(self, value=None):
            self.value = value

        def get_parameter(self, **kwargs):
            if self.value is None:
                raise ParameterNotFound()
            return {"Parameter": {"Value": self.value}}

    assert ssm_allowlist_loader(Ssm(), "p")().by_sender == {}
    assert ssm_allowlist_loader(Ssm(json.dumps({OWNER: "owner"})), "p")().by_sender == {OWNER: "owner"}


def test_parse_accounts_handles_both_formats():
    from relay.signal_api import parse_accounts

    assert parse_accounts(["+15550000000"]) == ["+15550000000"]
    assert parse_accounts([{"number": "+15550000000", "aci": "c64e"}]) == ["+15550000000"]
    assert parse_accounts([{"aci": "x"}, 5, None]) == [] and parse_accounts({}) == []
