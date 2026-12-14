"""Tests for the HTTP contract (gp_agent.server) and the Bedrock adapter."""

from __future__ import annotations

import base64
import io
import json

import pytest

from gp_agent import server
from gp_agent.bedrock import ConverseAgent, build_system_blocks, build_user_content_blocks
from gp_agent.persona import build_system_prompt, load_base_persona


class _Handler(server.RuntimeHandler):
    """Drive the handler without a socket."""

    def __init__(self, method, path, body=b""):  # noqa: D107 — bypass BaseHTTPRequestHandler init
        self.path = path
        self.headers = {"Content-Length": str(len(body))}
        self.rfile = io.BytesIO(body)
        self.wfile = io.BytesIO()
        self.status = None
        getattr(self, f"do_{method}")()

    def send_response(self, code, message=None):
        self.status = code

    def send_header(self, *args):
        pass

    def end_headers(self):
        pass

    def json(self):
        return json.loads(self.wfile.getvalue())


def test_ping_and_unknown_paths():
    assert _Handler("GET", "/ping").json() == {"status": "Healthy"}
    assert _Handler("GET", "/nope").status == 404
    assert _Handler("POST", "/nope").status == 404


def test_post_invocations_delegates_to_runtime(monkeypatch):
    class _RT:
        def handle_invocation(self, payload):
            return {"ok": True, "text": payload["message"]}

    monkeypatch.setattr(server, "get_runtime", lambda: _RT())
    h = _Handler("POST", "/invocations", json.dumps({"user_id": "o", "message": "hi"}).encode())
    assert h.status == 200 and h.json() == {"ok": True, "text": "hi"}


def test_post_invocations_invalid_json_and_runtime_crash(monkeypatch):
    assert _Handler("POST", "/invocations", b"{not json").status == 400
    assert _Handler("POST", "/invocations", b"[1]").status == 400

    class _Boom:
        def handle_invocation(self, payload):
            raise RuntimeError("x")

    monkeypatch.setattr(server, "get_runtime", lambda: _Boom())
    h = _Handler("POST", "/invocations", b"{}")
    assert h.status == 500 and h.json()["error"] == "INTERNAL_ERROR"


# --- persona ---------------------------------------------------------------------
def test_load_base_persona_concatenates_in_order_and_defaults(tmp_path):
    (tmp_path / "SOUL.md").write_text("soul")
    (tmp_path / "IDENTITY.md").write_text("identity")
    assert load_base_persona(str(tmp_path)) == "identity\n\nsoul"
    assert "personal assistant" in load_base_persona(str(tmp_path / "missing"))
    assert build_system_prompt("P", "") == "P"
    assert build_system_prompt("P", "M") == "P\n\nM"


def test_shipped_persona_is_general_purpose():
    persona = load_base_persona().lower()
    for word in ("gardening", "plant", "sprout", "telegram"):
        assert word not in persona


# --- Bedrock adapter ---------------------------------------------------------------
def test_system_blocks_cache_point_toggle():
    assert build_system_blocks("s", enable_prompt_cache=True)[-1] == {"cachePoint": {"type": "default"}}
    assert build_system_blocks("s", enable_prompt_cache=False) == [{"text": "s"}]


def test_user_content_blocks_decode_images_and_skip_bad_ones():
    good = base64.b64encode(b"png-bytes").decode()
    blocks = build_user_content_blocks(
        "what is this?",
        [{"data": good, "media_type": "image/png"}, {"data": good, "media_type": "text/plain"},
         {"data": None, "media_type": "image/png"}],
    )
    assert blocks == [
        {"image": {"format": "png", "source": {"bytes": b"png-bytes"}}},
        {"text": "what is this?"},
    ]


class _Bedrock:
    def __init__(self, text="ok", fail=False):
        self.calls = []
        self.text = text
        self.fail = fail

    def converse(self, **kwargs):
        self.calls.append(kwargs)
        if self.fail:
            raise RuntimeError("throttled")
        return {"output": {"message": {"content": [{"text": self.text}]}}}


def test_converse_agent_process_and_errors():
    client = _Bedrock("hi there")
    agent = ConverseAgent("m1", enable_prompt_cache=True, client=client)
    assert agent.process(system_prompt="S", message="hello") == "hi there"
    call = client.calls[0]
    assert call["modelId"] == "m1"
    assert call["messages"][0]["content"] == [{"text": "hello"}]
    with pytest.raises(RuntimeError):
        ConverseAgent("m", enable_prompt_cache=False, client=_Bedrock(fail=True)).process(
            system_prompt="S", message="x"
        )


def test_converse_agent_extraction_never_raises():
    agent = ConverseAgent("m", enable_prompt_cache=False, client=_Bedrock(fail=True))
    assert agent.extract_schedule_directives(user_message="u", assistant_reply="a", now_iso="t") == []
    ok = ConverseAgent("m", enable_prompt_cache=False,
                       client=_Bedrock('{"schedules": [{"expr": "rate(1 days)", "task": "x"}]}'))
    assert ok.extract_schedule_directives(user_message="u", assistant_reply="a", now_iso="t") == [
        {"expr": "rate(1 days)", "task": "x"}
    ]
