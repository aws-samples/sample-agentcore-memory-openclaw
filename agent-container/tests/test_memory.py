"""Tests for gp_agent.memory: metadata helpers, filtering, data-plane hooks."""

from __future__ import annotations

import pytest

import time
from datetime import datetime, timezone

from gp_agent import memory as mem
from gp_agent.memory import (
    AgentMemory,
    Confidence,
    MemoryContextRecord,
    build_created_after_filter,
    build_event_metadata,
    build_metadata_filters,
    build_metadata_map,
    filter_records_by_metadata,
    flatten_metadata,
    normalize_record,
    render_memory_context,
)


# --- metadata helpers -----------------------------------------------------------
def test_build_metadata_map_maps_each_python_type():
    moment = datetime(2026, 1, 1, tzinfo=timezone.utc)
    out = build_metadata_map(
        {"s": "x", "b": True, "n": 3, "l": ["a", "b"], "d": moment, "none": None, "e": ""}
    )
    assert out == {
        "s": {"stringValue": "x"},
        "b": {"numberValue": 1.0},
        "n": {"numberValue": 3.0},
        "l": {"stringListValue": ["a", "b"]},
        "d": {"dateTimeValue": moment},
    }


def test_flatten_metadata_unwraps_and_drops_reserved_keys():
    flat = flatten_metadata(
        {
            "category": {"stringValue": "person"},
            "entity": {"stringListValue": ["mom"]},
            "x-amz-agentcore-memory-createdAt": {"dateTimeValue": "t"},
            "already": "flat",
        }
    )
    assert flat == {"category": "person", "entity": ["mom"], "already": "flat"}


def test_metadata_round_trip():
    values = {"category": "work", "entity": ["acme", "boss"]}
    assert flatten_metadata(build_metadata_map(values)) == values


def test_build_event_metadata_stringvalue_only_and_drops_empties():
    out = build_event_metadata({"a": "x", "b": 2, "c": ["no"], "d": None, "e": "  "})
    assert out == {"a": {"stringValue": "x"}, "b": {"stringValue": "2"}}


def test_build_metadata_filters_splits_indexed_from_residual():
    server, residual = build_metadata_filters(
        {"category": "person", "entity": ["mom", "dad"], "topic": "birthday"}
    )
    assert residual == {"topic": "birthday"}
    assert {"left": {"metadataKey": "category"}, "operator": "EQUALS_TO",
            "right": {"metadataValue": {"stringValue": "person"}}} in server
    contains = [f for f in server if f["operator"] == "CONTAINS"]
    assert [f["right"]["metadataValue"]["stringValue"] for f in contains] == ["mom", "dad"]


def test_build_created_after_filter_uses_reserved_key():
    moment = datetime(2026, 6, 1, tzinfo=timezone.utc)
    f = build_created_after_filter(moment)
    assert f["left"]["metadataKey"] == mem.RESERVED_CREATED_AT_KEY
    assert f["operator"] == "AFTER"


def _rec(content, meta=None, conf=Confidence.INFERRED):
    return MemoryContextRecord(content=content, confidence_class=conf, metadata=meta or {})


def test_filter_records_by_metadata_scalar_list_and_case():
    records = [
        _rec("a", {"category": "Person", "entity": ["Mom"]}),
        _rec("b", {"category": "work"}),
        _rec("c", {}),
    ]
    assert [r.content for r in filter_records_by_metadata(records, {"category": "person"})] == ["a"]
    assert [r.content for r in filter_records_by_metadata(records, {"entity": "mom"})] == ["a"]
    assert filter_records_by_metadata(records, {}) == records


def test_normalize_record_classifies_and_flattens():
    record = normalize_record(
        {
            "memoryRecordId": "r1",
            "content": {"text": "Prefers window seats"},
            "metadata": {"strategy": "USER_PREFERENCE", "category": {"stringValue": "preference"}},
        }
    )
    assert record.content == "Prefers window seats"
    assert record.confidence_class is Confidence.EXPLICIT
    assert record.record_id == "r1"
    assert record.metadata["category"] == "preference"


def test_render_memory_context_empty_and_labels():
    assert render_memory_context([]) == ""
    text = render_memory_context([_rec("x", conf=Confidence.EXPLICIT), _rec("y")])
    assert "1. [Explicit] x" in text and "2. [Inferred] y" in text
    assert "gardener" not in text


# --- data-plane hooks -----------------------------------------------------------
class _Client:
    def __init__(self, *, records=None, raise_on=None, delay=0.0, batch=None):
        self.calls = []
        self._records = records or []
        self._raise_on = raise_on or set()
        self._delay = delay
        self._batch = batch or {"successfulRecords": [], "failedRecords": []}

    def retrieve_memory_records(self, **kwargs):
        self.calls.append(("retrieve", kwargs))
        if self._delay:
            time.sleep(self._delay)
        if "retrieve" in self._raise_on:
            raise RuntimeError("boom")
        return {"memoryRecordSummaries": self._records}

    def create_event(self, **kwargs):
        self.calls.append(("create_event", kwargs))
        if "create_event" in self._raise_on:
            raise RuntimeError("boom")
        return {}

    def batch_create_memory_records(self, **kwargs):
        self.calls.append(("batch", kwargs))
        if "batch" in self._raise_on:
            raise RuntimeError("boom")
        return self._batch


def test_retrieve_uses_namespace_path_and_pushes_filters_down():
    client = _Client(records=[{"content": {"text": "t"}, "metadata": {"topic": "x"}}])
    out = AgentMemory("m1", client=client).retrieve(
        "owner", "q", metadata_filters={"category": "person", "topic": "x"}
    )
    _, kwargs = client.calls[0]
    assert kwargs["memoryId"] == "m1"
    assert kwargs["namespacePath"] == "user/owner/memory"
    assert "namespace" not in kwargs
    assert kwargs["searchCriteria"]["metadataFilters"][0]["left"]["metadataKey"] == "category"
    assert [r.content for r in out] == ["t"]


def test_retrieve_error_returns_empty():
    assert AgentMemory("m", client=_Client(raise_on={"retrieve"})).retrieve("owner", "q") == []


def test_retrieve_timeout_returns_empty(monkeypatch):
    monkeypatch.setattr(mem, "MEMORY_RETRIEVE_TIMEOUT_SECONDS", 0.05)
    assert AgentMemory("m", client=_Client(delay=0.5)).retrieve("owner", "q") == []


def test_persist_keys_event_by_actor_and_session():
    client = _Client()
    ok = AgentMemory("m", client=client).persist(
        "owner", "s1", [{"role": "user", "content": "hi"}, {"role": "assistant", "content": "yo"}]
    )
    assert ok
    _, kwargs = client.calls[0]
    assert kwargs["actorId"] == "owner" and kwargs["sessionId"] == "s1"
    roles = [p["conversational"]["role"] for p in kwargs["payload"]]
    assert roles == ["USER", "ASSISTANT"]
    assert "metadata" not in kwargs


def test_persist_failure_is_non_fatal():
    assert AgentMemory("m", client=_Client(raise_on={"create_event"})).persist("o", "s", []) is False


def test_write_records_counts_and_degrades():
    client = _Client(batch={"successfulRecords": [1, 2], "failedRecords": [3]})
    assert AgentMemory("m", client=client).write_records([{"x": 1}]) == 2
    assert AgentMemory("m", client=_Client(raise_on={"batch"})).write_records([{"x": 1}]) == 0
    assert AgentMemory("m", client=_Client()).write_records([]) == 0


def test_events_to_messages_orders_merges_and_trims():
    from gp_agent.memory import events_to_messages

    def ev(*pairs):
        return {"payload": [{"conversational": {"role": r, "content": {"text": t}}} for r, t in pairs]}

    newest_first = [ev(("USER", "q3")), ev(("USER", "q2"), ("ASSISTANT", "a2")), ev(("ASSISTANT", "a1"))]
    assert events_to_messages(newest_first) == [
        {"role": "user", "content": [{"text": "q2"}]},
        {"role": "assistant", "content": [{"text": "a2"}]},
    ]
    assert events_to_messages([]) == []


class _RecordClient:
    def __init__(self, namespaces):
        self.namespaces = namespaces
        self.deleted = []
        self.created = []

    def get_memory_record(self, **kwargs):
        return {"memoryRecord": {"namespaces": self.namespaces}}

    def delete_memory_record(self, **kwargs):
        self.deleted.append(kwargs["memoryRecordId"])

    def list_events(self, **kwargs):
        raise RuntimeError("down")

    def batch_create_memory_records(self, **kwargs):
        self.created.extend(kwargs["records"])
        return {"successfulRecords": [{}], "failedRecords": []}


@pytest.mark.parametrize("namespaces,ok", [
    (["user/owner/memory"], True), (["/user/owner/memory/"], True),
    (["/user/other/memory/"], False), (["/user/owner2/memory/"], False), ([], False),
])
def test_forget_only_deletes_the_users_own_records(namespaces, ok):
    client = _RecordClient(namespaces)
    assert AgentMemory("m", client=client).forget("owner", "mem-1") is ok
    assert client.deleted == (["mem-1"] if ok else [])


def test_remember_writes_to_user_namespace_and_history_degrades():
    client = _RecordClient([])
    memory = AgentMemory("m", client=client)
    assert memory.remember("owner", "The user likes jazz.", category="preference")
    record = client.created[0]
    assert record["namespaces"] == ["user/owner/memory"]
    assert record["metadata"]["category"] == {"stringValue": "preference"}
    assert memory.recent_turns("owner", "s", 10) == []
