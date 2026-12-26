"""Tests for the HTTP contract (gp_agent.server) and the Bedrock adapter."""

from __future__ import annotations

import base64
import io
import json

import pytest

from gp_agent import server
from gp_agent import bedrock
from gp_agent.bedrock import StrandsAgent, build_user_content_blocks, final_text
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


class _FakeCore:
    """Stands in for strands.Agent: records construction and the prompt."""

    instances = []

    def __init__(self, *, model, system_prompt, tools, callback_handler, messages=None):
        self.model, self.system_prompt, self.tools = model, system_prompt, tools
        self.messages = messages
        self.callback_handler = callback_handler
        _FakeCore.instances.append(self)

    def __call__(self, prompt):
        self.prompt = prompt
        if self.messages is not None:
            self.messages.append({"role": "user", "content": prompt})  # strands mutates history

        class _Result:
            message = {"role": "assistant", "content": [{"reasoningContent": {}}, {"text": " hi "}, {"text": "there"}]}

        return _Result()


def test_final_text_joins_text_blocks_only():
    assert final_text({"content": [{"toolUse": {}}, {"text": "a"}, {"text": "b "}]}) == "a\nb"
    assert final_text(None) == ""


def test_strands_agent_chat_and_reminder(monkeypatch):
    monkeypatch.setenv("AWS_REGION", "us-west-2")
    monkeypatch.setattr(bedrock, "StrandsAgentCore", _FakeCore)
    _FakeCore.instances.clear()
    agent = StrandsAgent("model-1", enable_prompt_cache=True)
    history = [{"role": "user", "content": [{"text": "q"}]}, {"role": "assistant", "content": [{"text": "a"}]}]
    out = agent.chat(system_prompt="S", history=history, message="hello", tools=["t"])
    assert out == "hi\nthere"
    core = _FakeCore.instances[0]
    assert core.system_prompt == "S" and core.tools == ["t"] and core.callback_handler is None
    assert core.prompt == [{"text": "hello"}]
    assert len(history) == 2  # caller's history is not mutated
    assert core.model.get_config()["model_id"] == "model-1"
    assert "temperature" not in core.model.get_config()
    assert agent.compose_reminder(system_prompt="S", message="due") == "hi\nthere"
    assert _FakeCore.instances[1].tools == []
    # Chat rereads its prompt, so it is cached; a one-off prompt isn't worth storing.
    assert core.model.get_config().get("cache_config")
    assert not _FakeCore.instances[1].model.get_config().get("cache_config")
