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

    def send(self, account, recipient, text, styled=True):
        if self.fail_send:
            raise SignalApiError("down")
        self.sent.append((recipient, text))
        return 1700000000000 + len(self.sent)

    def remote_delete(self, account, recipient, timestamp):
        self.deleted = (recipient, timestamp)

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



class FakeVault:
    def __init__(self, result=None):
        self.result = result or {"ok": True}
        self.calls = []

    def call(self, op, user_id, **fields):
        self.calls.append((op, user_id, fields))
        return self.result

    def store(self, user_id, findings):
        self.calls.append(("store", user_id, [f.value for f in findings]))
        return [f.kind for f in findings]


def test_vault_commands_never_reach_andy(caplog, monkeypatch):
    import relay.main as main_mod

    timers = []

    class FakeTimer:
        def __init__(self, delay, fn, args):
            timers.append((delay, fn, args))
            self.daemon = False

        def start(self):
            pass

    monkeypatch.setattr(main_mod.threading, "Timer", FakeTimer)
    relay = _relay()
    relay.vault_admin = FakeVault({"ok": True, "value": "123-45-6789"})
    caplog.set_level("INFO")
    relay.handle_event(_event("/vault reveal SSN 482913"))
    assert relay.agentcore.calls == []
    assert relay.vault_admin.calls == [("reveal", "owner", {"label": "ssn", "pin": "482913"})]
    assert "123-45-6789" in relay.api.sent[0][1] and "deletes itself" in relay.api.sent[0][1]
    assert "482913" not in caplog.text and "123-45-6789" not in caplog.text
    # The reveal is deleted after two minutes.
    delay, fn, args = timers[0]
    assert 119 < delay <= 120
    fn(*args)
    assert relay.api.deleted == (OWNER, 1700000000001)


def test_vault_errors_and_help():
    relay = _relay()
    relay.vault_admin = FakeVault({"ok": False, "error": "LOCKED"})
    relay.handle_event(_event("/vault delete ssn 000000", ts=2))
    relay.handle_event(_event("/vault", ts=3))
    assert "locked" in relay.api.sent[0][1] and "/vault list" in relay.api.sent[1][1]
    assert relay.vault_admin.calls == [("delete", "owner", {"label": "ssn", "pin": "000000"})]


def test_sensitive_values_are_vaulted_before_andy_sees_them():
    relay = _relay(body={"ok": True, "text": "Stored your ⟦vault:ssn⟧."})
    relay.vault_store = FakeVault()
    relay.handle_event(_event("my ssn is 123-45-6789"))
    payload = json.loads(relay.agentcore.calls[0]["payload"])
    assert payload["message"] == "my ssn is ⟦vault:ssn⟧"
    assert payload["redactions"] == [{"label": "ssn", "kind": "ssn", "stored": True}]
    assert relay.vault_store.calls == [("store", "owner", ["123-45-6789"])]
    assert relay.api.sent[0][1] == "Stored your 🔐ssn."


def test_notices_go_out_verbatim_as_separate_plain_messages():
    relay = _relay(body={"ok": True, "text": "Ready for your **✅**.",
                         "notices": ["📨 Reply ✅ to send:\n\nTo: bob@example.com\n\n5*3*2 = 30"]})
    sent_styles = []
    original = relay.api.send

    def spy(account, recipient, text, styled=True):
        sent_styles.append(styled)
        return original(account, recipient, text, styled)

    relay.api.send = spy
    relay.handle_event(_event("send bob the maths"))
    assert [t for _, t in relay.api.sent] == ["Ready for your **✅**.", "📨 Reply ✅ to send:\n\nTo: bob@example.com\n\n5*3*2 = 30"]
    assert sent_styles == [True, False]


def test_reveal_deletes_survive_a_restart(tmp_path, monkeypatch):
    import relay.main as main_mod

    timers = []

    class FakeTimer:
        def __init__(self, delay, fn, args):
            timers.append((delay, fn, args))
            self.daemon = False

        def start(self):
            pass

    monkeypatch.setattr(main_mod.threading, "Timer", FakeTimer)
    path = str(tmp_path / "pending.json")
    relay = _relay()
    relay.pending_deletes_path = path
    relay.vault_admin = FakeVault({"ok": True, "value": "123-45-6789"})
    relay.handle_event(_event("/vault reveal SSN 482913"))
    assert "123-45-6789" not in open(path).read()  # only who and which message

    # The task restarts before the timer fires: the new relay deletes it.
    restarted = _relay()
    restarted.pending_deletes_path = path
    restarted.resume_pending_deletes()
    delay, fn, args = timers[-1]
    assert 0 < delay <= 120
    fn(*args)
    assert restarted.api.deleted == (OWNER, 1700000000001)
    assert json.load(open(path)) == []

    # Nothing left to resume, and a missing or broken file is harmless.
    count = len(timers)
    restarted.resume_pending_deletes()
    open(path, "w").write("not json")
    restarted.resume_pending_deletes()
    _relay().resume_pending_deletes()
    assert len(timers) == count
