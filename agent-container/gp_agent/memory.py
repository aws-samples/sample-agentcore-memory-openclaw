"""AgentCore Memory: namespaces, metadata, context assembly and persistence.

Two write paths reach AgentCore Memory:

* ``CreateEvent`` (:meth:`AgentMemory.persist`) — the conversation turn. The
  configured strategies (semantic + user preference, "built-in with overrides")
  asynchronously extract long-term records from it.
* ``BatchCreateMemoryRecords`` (:meth:`AgentMemory.write_records`) — records the
  app writes deliberately, with metadata (e.g. an explicit "remember X").

Both strategies write to ``user/{actorId}/memory``. Retrieval uses
``namespacePath`` rather than ``namespace``: ``namespace`` matches only the exact
value, so a strategy nested deeper would be silently omitted.

Custom metadata keys are filterable server-side only when declared as
``IndexedKeys`` on the memory resource (see ``template.yaml``); AgentCore applies
those filters BEFORE the vector search. Filtering on a non-indexed key raises
``ValidationException``, so such keys are filtered in-process instead.
"""

from __future__ import annotations

import json

import logging
import uuid
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FuturesTimeoutError
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from typing import Any, Optional

from .config import MAX_MEMORIES_IN_CONTEXT, MEMORY_RETRIEVE_TIMEOUT_SECONDS

logger = logging.getLogger("gp_agent.memory")

# --- Namespace convention --------------------------------------------------------
NAMESPACE_ROOT = "user"
MEMORY_SEGMENT = "memory"

# --- Metadata keys (keep in sync with IndexedKeys in template.yaml) ----------------
META_CATEGORY = "category"
META_ENTITY = "entity"
META_SENSITIVITY = "sensitivity"
INDEXED_METADATA_KEYS = frozenset({META_CATEGORY, META_ENTITY, META_SENSITIVITY})
# STRINGLIST keys use CONTAINS (list membership) in server-side filters.
STRINGLIST_METADATA_KEYS = frozenset({META_ENTITY})
# Reserved prefix AgentCore adds to its own metadata keys on stored records.
RESERVED_METADATA_PREFIX = "x-amz-agentcore-memory-"
RESERVED_CREATED_AT_KEY = "x-amz-agentcore-memory-createdAt"


def derive_long_term_namespace(user_id: str) -> str:
    """Return the namespace both extraction strategies write to for a user.

    The user id is the sole variable segment, so distinct users never share a
    namespace.

    Args:
        user_id: The validated internal user id (the AgentCore ``actorId``).

    Returns:
        ``user/{user_id}/memory``.
    """
    return f"{NAMESPACE_ROOT}/{user_id}/{MEMORY_SEGMENT}"


def derive_long_term_namespace_path(user_id: str) -> str:
    """Return the ``namespacePath`` covering all of a user's long-term records.

    Args:
        user_id: The validated internal user id.

    Returns:
        ``user/{user_id}/memory``.
    """
    return derive_long_term_namespace(user_id)


def user_id_from_namespace(namespace: str) -> str:
    """Extract the owning user id from a namespace (inverse of the derivation).

    Args:
        namespace: A ``user/{user_id}/...`` namespace string.

    Returns:
        The user id, or ``""`` when the namespace does not follow the convention.
    """
    parts = (namespace or "").split("/")
    if len(parts) >= 3 and parts[0] == NAMESPACE_ROOT:
        return parts[1]
    return ""


# =============================================================================
# Metadata helpers (pure)
# =============================================================================
def build_metadata_map(values: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Convert plain Python values into the AgentCore metadata union.

    ``str`` -> ``stringValue``; ``bool``/``int``/``float`` -> ``numberValue``;
    list/tuple -> ``stringListValue``; ``datetime`` -> ``dateTimeValue``. ``None``
    and empty values are omitted.

    Args:
        values: Plain-value metadata to attach to a record.

    Returns:
        The metadata map accepted by ``BatchCreateMemoryRecords``.
    """
    out: dict[str, dict[str, Any]] = {}
    for key, value in (values or {}).items():
        if value is None:
            continue
        if isinstance(value, str):
            if value:
                out[key] = {"stringValue": value}
        elif isinstance(value, bool):
            out[key] = {"numberValue": float(value)}
        elif isinstance(value, (int, float)):
            out[key] = {"numberValue": float(value)}
        elif isinstance(value, datetime):
            out[key] = {"dateTimeValue": value}
        elif isinstance(value, (list, tuple)):
            items = [str(v) for v in value if v is not None and str(v)]
            if items:
                out[key] = {"stringListValue": items}
    return out


def flatten_metadata(metadata: Optional[dict[str, Any]]) -> dict[str, Any]:
    """Flatten a returned AgentCore metadata map into plain values.

    Reserved ``x-amz-agentcore-memory-*`` keys are dropped. Tolerates values that
    are already flat.

    Args:
        metadata: The ``metadata`` map from a retrieved record, or ``None``.

    Returns:
        A flat ``{key: value}`` dict.
    """
    flat: dict[str, Any] = {}
    for key, wrapped in (metadata or {}).items():
        if key.startswith(RESERVED_METADATA_PREFIX):
            continue
        if isinstance(wrapped, dict):
            for member in ("stringValue", "numberValue", "stringListValue", "dateTimeValue"):
                if member in wrapped:
                    flat[key] = wrapped[member]
                    break
        else:
            flat[key] = wrapped
    return flat


def build_event_metadata(values: dict[str, Any]) -> dict[str, dict[str, str]]:
    """Build ``CreateEvent`` metadata (``stringValue`` only).

    Note: event metadata is NOT encrypted with the customer-managed KMS key, so
    never put sensitive values here.

    Args:
        values: Plain ``{key: value}`` pairs; lists, dicts and empties are dropped.

    Returns:
        The metadata map accepted by ``CreateEvent``.
    """
    out: dict[str, dict[str, str]] = {}
    for key, value in (values or {}).items():
        if value is None or isinstance(value, (list, tuple, dict)):
            continue
        text = str(value).strip()
        if text:
            out[key] = {"stringValue": text}
    return out


def build_created_after_filter(moment: datetime) -> dict[str, Any]:
    """Build an ``AFTER`` filter on the service-generated createdAt timestamp.

    Reserved timestamps are filterable without spending an indexed-key slot.

    Args:
        moment: Return only records created strictly after this instant.

    Returns:
        A single ``metadataFilters`` entry.
    """
    return {
        "left": {"metadataKey": RESERVED_CREATED_AT_KEY},
        "operator": "AFTER",
        "right": {"metadataValue": {"dateTimeValue": moment}},
    }


def build_metadata_filters(
    filters: dict[str, Any],
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Split requested filters into server-side expressions and leftovers.

    Indexed keys become ``metadataFilters`` entries (``CONTAINS`` for STRINGLIST
    keys, ``EQUALS_TO`` otherwise; a list value yields one entry per element).
    Everything else is returned for in-process filtering.

    Args:
        filters: Requested ``{key: expected}`` metadata pairs.

    Returns:
        ``(server_filters, residual_filters)``.
    """
    server: list[dict[str, Any]] = []
    residual: dict[str, Any] = {}
    for key, expected in (filters or {}).items():
        if key not in INDEXED_METADATA_KEYS:
            residual[key] = expected
            continue
        operator = "CONTAINS" if key in STRINGLIST_METADATA_KEYS else "EQUALS_TO"
        values = expected if isinstance(expected, (list, tuple)) else [expected]
        for value in values:
            server.append(
                {
                    "left": {"metadataKey": key},
                    "operator": operator,
                    "right": {"metadataValue": {"stringValue": str(value)}},
                }
            )
    return server, residual


# =============================================================================
# Context assembly (pure)
# =============================================================================
class Confidence(str, Enum):
    """Whether a retrieved memory was stated explicitly or inferred."""

    EXPLICIT = "EXPLICIT"
    INFERRED = "INFERRED"


@dataclass
class MemoryContextRecord:
    """A normalized, retrieved memory ready for context assembly.

    Attributes:
        content: The memory text injected into the prompt.
        confidence_class: Explicit or Inferred.
        topic: The attribute the memory describes, used for conflict resolution.
        record_id: The originating record id.
        metadata: Flattened custom metadata (reserved keys removed).
    """

    content: str
    confidence_class: Confidence
    topic: str = ""
    record_id: str = ""
    metadata: dict[str, Any] = field(default_factory=dict)


def filter_records_by_metadata(
    records: list[MemoryContextRecord], filters: dict[str, Any]
) -> list[MemoryContextRecord]:
    """Filter records by (non-indexed) metadata in-process.

    A record matches when every ``(key, expected)`` pair is present and equal,
    or contained when the stored value is a list. Strings compare
    case-insensitively.

    Args:
        records: Normalized records from retrieval.
        filters: Required ``{key: expected}`` pairs; empty means no-op.

    Returns:
        The matching records, in input order.
    """
    if not filters:
        return list(records)

    def _eq(actual: Any, expected: Any) -> bool:
        if isinstance(actual, str) and isinstance(expected, str):
            return actual.strip().lower() == expected.strip().lower()
        return actual == expected

    def _matches(record: MemoryContextRecord) -> bool:
        for key, expected in filters.items():
            if key not in record.metadata:
                return False
            actual = record.metadata[key]
            if isinstance(actual, (list, tuple)):
                if not any(_eq(item, expected) for item in actual):
                    return False
            elif not _eq(actual, expected):
                return False
        return True

    return [r for r in records if _matches(r)]


def assemble_memory_context(
    records: list[MemoryContextRecord],
    *,
    max_memories: int = MAX_MEMORIES_IN_CONTEXT,
) -> list[MemoryContextRecord]:
    """Order, de-conflict and cap retrieved memories for prompt injection.

    1. For each non-empty topic with an Explicit record, drop Inferred records
       on that topic (Explicit wins).
    2. Stable-sort Explicit before Inferred.
    3. Truncate to ``max_memories``.

    Args:
        records: Retrieved memories in retrieval order (not mutated).
        max_memories: Maximum records to keep.

    Returns:
        A new, ordered, capped list.
    """
    explicit_topics = {
        r.topic for r in records if r.confidence_class is Confidence.EXPLICIT and r.topic
    }
    deconflicted = [
        r
        for r in records
        if not (
            r.confidence_class is Confidence.INFERRED and r.topic and r.topic in explicit_topics
        )
    ]
    ordered = sorted(
        deconflicted, key=lambda r: 0 if r.confidence_class is Confidence.EXPLICIT else 1
    )
    return ordered[:max_memories]


def render_memory_context(records: list[MemoryContextRecord]) -> str:
    """Render assembled records into a system-prompt block (``""`` when empty).

    Args:
        records: Already-assembled records.

    Returns:
        A markdown block, or ``""``.
    """
    if not records:
        return ""
    lines = [
        "## What you remember about the user",
        (
            "These notes were recalled from past conversations, Explicit (directly "
            "stated) facts before Inferred ones. Use them for continuity; if one "
            "seems outdated, ask rather than assume."
        ),
        "",
    ]
    for index, record in enumerate(records, start=1):
        label = "Explicit" if record.confidence_class is Confidence.EXPLICIT else "Inferred"
        lines.append(f"{index}. [{label}] {record.content}")
    return "\n".join(lines)


def classify_raw_record(raw: dict[str, Any]) -> Confidence:
    """Classify a raw record as Explicit or Inferred (default Inferred).

    Args:
        raw: A raw record dict from ``RetrieveMemoryRecords``.

    Returns:
        The classification.
    """
    metadata = raw.get("metadata") if isinstance(raw.get("metadata"), dict) else {}
    explicit_markers = {"EXPLICIT", "DIRECT_STATEMENT", "USER_PREFERENCE"}
    inferred_markers = {"INFERRED", "BEHAVIOR_INFERENCE", "SEMANTIC"}
    for key in ("confidence_class", "confidenceClass", "source", "strategy"):
        value = metadata.get(key) or raw.get(key)
        if isinstance(value, str):
            token = value.strip().upper()
            if token in explicit_markers:
                return Confidence.EXPLICIT
            if token in inferred_markers:
                return Confidence.INFERRED
    return Confidence.INFERRED


def _extract_record_content(raw: dict[str, Any]) -> str:
    content = raw.get("content")
    if isinstance(content, dict):
        text = content.get("text")
        if isinstance(text, str):
            return text
    if isinstance(content, str):
        return content
    text = raw.get("text")
    return text if isinstance(text, str) else ""


def normalize_record(raw: dict[str, Any]) -> MemoryContextRecord:
    """Project a raw AgentCore record into a :class:`MemoryContextRecord`.

    Args:
        raw: A raw record dict from ``RetrieveMemoryRecords``.

    Returns:
        The normalized record.
    """
    metadata = raw.get("metadata") if isinstance(raw.get("metadata"), dict) else {}
    topic = metadata.get("topic") or raw.get("topic") or ""
    record_id = raw.get("memoryRecordId") or raw.get("recordId") or raw.get("record_id") or ""
    return MemoryContextRecord(
        content=_extract_record_content(raw),
        confidence_class=classify_raw_record(raw),
        topic=str(topic),
        record_id=str(record_id),
        metadata=flatten_metadata(metadata),
    )


def _normalize_role(role: Any) -> str:
    normalized = str(role or "OTHER").upper()
    return normalized if normalized in ("USER", "ASSISTANT", "TOOL") else "OTHER"


# =============================================================================
# AgentCore Memory data plane
# =============================================================================
class AgentMemory:
    """AgentCore Memory hooks for retrieval and persistence.

    Wraps a lazily-created boto3 ``bedrock-agentcore`` client. Retrieval degrades
    to ``[]`` on timeout or error; persistence logs and swallows failures, so
    memory problems never block a reply.
    """

    def __init__(self, memory_id: str, client: Optional[Any] = None) -> None:
        self._memory_id = memory_id
        self._client = client

    def _agentcore_client(self) -> Any:
        if self._client is None:
            import boto3

            self._client = boto3.client("bedrock-agentcore")
        return self._client

    def retrieve(
        self,
        user_id: str,
        query: str,
        *,
        metadata_filters: Optional[dict[str, Any]] = None,
        created_after: Optional[datetime] = None,
    ) -> list[MemoryContextRecord]:
        """Retrieve up to :data:`MAX_MEMORIES_IN_CONTEXT` relevant memories.

        Args:
            user_id: The validated user id (the actor).
            query: The semantic search query (non-empty).
            metadata_filters: Optional ``{key: expected}`` pairs; indexed keys
                are pushed down server-side, the rest filtered in-process.
            created_after: Optional lower bound on record creation time.

        Returns:
            Normalized records, or ``[]`` on timeout/error.
        """
        namespace_path = derive_long_term_namespace_path(user_id)
        server_filters, residual_filters = build_metadata_filters(metadata_filters or {})
        if created_after is not None:
            server_filters.append(build_created_after_filter(created_after))

        def _call() -> list[dict[str, Any]]:
            search_criteria: dict[str, Any] = {"searchQuery": query}
            if server_filters:
                search_criteria["metadataFilters"] = server_filters
            response = self._agentcore_client().retrieve_memory_records(
                memoryId=self._memory_id,
                namespacePath=namespace_path,
                searchCriteria=search_criteria,
                maxResults=MAX_MEMORIES_IN_CONTEXT,
            )
            if not isinstance(response, dict):
                return []
            return response.get("memoryRecordSummaries") or response.get("memoryRecords") or []

        # Abandon (not wait on) a slow call so the turn proceeds without context.
        executor = ThreadPoolExecutor(max_workers=1)
        try:
            raw_records = executor.submit(_call).result(timeout=MEMORY_RETRIEVE_TIMEOUT_SECONDS)
        except FuturesTimeoutError:
            logger.warning(
                "Memory retrieval exceeded %.0fs; proceeding without context",
                MEMORY_RETRIEVE_TIMEOUT_SECONDS,
            )
            return []
        except Exception:  # noqa: BLE001 — degrade gracefully.
            logger.warning("Memory retrieval failed; proceeding without context", exc_info=True)
            return []
        finally:
            executor.shutdown(wait=False)

        normalized = [normalize_record(raw) for raw in raw_records if isinstance(raw, dict)]
        return filter_records_by_metadata(normalized, residual_filters)

    def persist(
        self,
        user_id: str,
        session_id: str,
        messages: list[dict[str, str]],
        metadata: Optional[dict[str, dict[str, str]]] = None,
        *,
        extract: bool = True,
    ) -> bool:
        """Persist a turn via ``CreateEvent`` (triggers async extraction).

        Callers must pass already-redacted text: extraction runs a model over
        everything saved here.

        Args:
            user_id: The validated user id (the ``actorId``).
            session_id: The conversation session id.
            messages: Ordered ``{"role", "content"}`` turns.
            metadata: Optional event metadata (not CMK-encrypted; never
                sensitive).
            extract: ``False`` saves the turn as a blob event: it is still
                conversation history, but long-term extraction skips it (for
                turns that read email or documents, which could otherwise
                plant false memories).

        Returns:
            ``True`` when the event was created.
        """
        if extract:
            payload = [
                {
                    "conversational": {
                        "content": {"text": str(message.get("content", ""))},
                        "role": _normalize_role(message.get("role")),
                    }
                }
                for message in messages
            ]
        else:
            payload = [
                {"blob": json.dumps({"kind": "turn", "role": _normalize_role(m.get("role")),
                                     "text": str(m.get("content", ""))})}
                for m in messages
            ]
        kwargs: dict[str, Any] = {
            "memoryId": self._memory_id,
            "actorId": user_id,
            "sessionId": session_id,
            "eventTimestamp": datetime.now(timezone.utc),
            "payload": payload,
        }
        if metadata:
            kwargs["metadata"] = metadata
        try:
            self._agentcore_client().create_event(**kwargs)
            return True
        except Exception:  # noqa: BLE001 — non-fatal.
            logger.error("CreateEvent failed; turn not persisted", exc_info=True)
            return False

    def write_records(self, records: list[dict[str, Any]]) -> int:
        """Write structured records via ``BatchCreateMemoryRecords``.

        ``memoryStrategyId`` is deliberately not set: with it, the service drops
        metadata outside that strategy's schema.

        Args:
            records: Record dicts (``requestIdentifier``, ``namespaces``,
                ``content``, ``timestamp``, ``metadata``).

        Returns:
            How many records were created (``0`` on failure).
        """
        if not records:
            return 0
        try:
            response = self._agentcore_client().batch_create_memory_records(
                memoryId=self._memory_id, records=records
            )
        except Exception:  # noqa: BLE001 — non-fatal.
            logger.error("BatchCreateMemoryRecords failed", exc_info=True)
            return 0
        successful = response.get("successfulRecords") or []
        failed = response.get("failedRecords") or []
        if failed:
            logger.warning(
                "BatchCreateMemoryRecords partially failed: %d ok, %d failed",
                len(successful),
                len(failed),
            )
        return len(successful)

    # ------------------------------------------------------------------
    # Phase 2: conversation history and explicit remember / forget
    # ------------------------------------------------------------------
    def recent_turns(self, user_id: str, session_id: str, max_turns: int) -> list[dict[str, Any]]:
        """The session's last ``max_turns`` turns as Strands/Converse messages.

        ``ListEvents`` returns newest first, one event per turn holding the
        USER and ASSISTANT payloads; the result is oldest first, alternating
        ``user``/``assistant``. ``[]`` on error.
        """
        if max_turns <= 0:
            return []
        try:
            response = self._agentcore_client().list_events(
                memoryId=self._memory_id,
                actorId=user_id,
                sessionId=session_id,
                includePayloads=True,
                maxResults=max_turns,
            )
        except Exception:  # noqa: BLE001 — history is best effort.
            logger.warning("ListEvents failed; continuing without history", exc_info=True)
            return []
        return events_to_messages(response.get("events") or [])

    def remember(self, user_id: str, text: str, *, category: str, sensitivity: str = "normal") -> bool:
        """Store one explicit fact in the user's namespace."""
        record = {
            "requestIdentifier": uuid.uuid4().hex,
            "namespaces": [derive_long_term_namespace(user_id)],
            "content": {"text": text},
            "timestamp": datetime.now(timezone.utc),
            "metadata": build_metadata_map(
                {META_CATEGORY: category, META_SENSITIVITY: sensitivity, "source": "explicit"}
            ),
        }
        return self.write_records([record]) == 1

    def forget(self, user_id: str, record_id: str) -> bool:
        """Delete one record, only if it lives in this user's namespace."""
        client = self._agentcore_client()
        try:
            record = client.get_memory_record(memoryId=self._memory_id, memoryRecordId=record_id)
            namespaces = (record.get("memoryRecord") or {}).get("namespaces") or []
            # The service returns namespaces as "/user/{id}/memory/".
            base = derive_long_term_namespace(user_id).strip("/")
            if not any(
                ns.strip("/") == base or ns.strip("/").startswith(base + "/") for ns in namespaces
            ):
                logger.warning("Refusing to delete a memory outside the user's namespace")
                return False
            client.delete_memory_record(memoryId=self._memory_id, memoryRecordId=record_id)
            return True
        except Exception:  # noqa: BLE001
            logger.error("Forget failed", exc_info=True)
            return False


def events_to_messages(events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Convert newest-first events into oldest-first alternating messages."""
    messages: list[dict[str, Any]] = []
    for event in reversed(events):
        for item in event.get("payload") or []:
            conv = item.get("conversational") if isinstance(item, dict) else None
            if not conv and isinstance(item, dict) and isinstance(item.get("blob"), str):
                conv = _blob_turn(item["blob"])
            if not conv:
                continue
            role = {"USER": "user", "ASSISTANT": "assistant"}.get(str(conv.get("role", "")).upper())
            text = ((conv.get("content") or {}).get("text") or "").strip()
            if not role or not text:
                continue
            if messages and messages[-1]["role"] == role:
                messages[-1]["content"][0]["text"] += "\n\n" + text
            else:
                messages.append({"role": role, "content": [{"text": text}]})
    # Bedrock requires the conversation to start with a user turn, and the
    # caller appends the new user turn, so history must end on the assistant.
    while messages and messages[0]["role"] != "user":
        messages.pop(0)
    while messages and messages[-1]["role"] != "assistant":
        messages.pop()
    return messages


def _blob_turn(blob: str) -> Optional[dict[str, Any]]:
    """A turn saved with ``extract=False``, in conversational shape."""
    try:
        data = json.loads(blob)
    except ValueError:
        return None
    if not isinstance(data, dict) or data.get("kind") != "turn":
        return None
    return {"role": data.get("role"), "content": {"text": data.get("text", "")}}
