"""Model adapter: Amazon Bedrock Converse.

Interim agent for Phase 1: one Converse call per turn, text and images on the
same path. Phase 2 replaces :class:`ConverseAgent.process` with a Strands
``Agent`` (tools, MCP, policy hooks); the one-shot helpers
(:meth:`compose_reminder`, :meth:`extract_schedule_directives`) stay as direct
Converse calls because they are not agentic turns.
"""

from __future__ import annotations

import base64
import logging
from datetime import datetime, timezone
from typing import Any, Optional

from .scheduling import (
    SCHEDULE_EXTRACTION_SYSTEM_PROMPT,
    build_schedule_extraction_user_prompt,
    parse_extracted_schedules,
)

logger = logging.getLogger("gp_agent.bedrock")

# Token caps. Claude Haiku 5.5 thinks by default and thinking counts toward
# maxTokens, so even short outputs (reminders, schedule extraction) need room.
# No temperature/topP/topK: Haiku 5.5 rejects non-default sampling values.
_CHAT_MAX_TOKENS = 8192
_SHORT_MAX_TOKENS = 2048

# Supported attachment media types -> Converse image.format.
IMAGE_FORMAT_BY_MEDIA_TYPE = {
    "image/jpeg": "jpeg",
    "image/jpg": "jpeg",
    "image/png": "png",
    "image/gif": "gif",
    "image/webp": "webp",
}


def build_system_blocks(system_prompt: str, *, enable_prompt_cache: bool) -> list[dict[str, Any]]:
    """Build Converse ``system`` blocks, with a ``cachePoint`` after the prompt.

    Args:
        system_prompt: Persona plus memory context.
        enable_prompt_cache: Whether to add the ``cachePoint``.

    Returns:
        The Converse ``system`` list.
    """
    blocks: list[dict[str, Any]] = [{"text": system_prompt}]
    if enable_prompt_cache:
        blocks.append({"cachePoint": {"type": "default"}})
    return blocks


def build_user_content_blocks(message: str, images: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Build Converse user content: image blocks, then the text block.

    Images are ``{"data": <base64>, "media_type": <mime>}``; unsupported or
    undecodable ones are skipped.

    Args:
        message: The user's text.
        images: Image attachments.

    Returns:
        The Converse ``content`` list.
    """
    blocks: list[dict[str, Any]] = []
    for image in images or []:
        media_type = str(image.get("media_type", "")).lower()
        image_format = IMAGE_FORMAT_BY_MEDIA_TYPE.get(media_type)
        data = image.get("data")
        if not image_format or not isinstance(data, str):
            logger.warning("Skipping image with unsupported media type %r", media_type)
            continue
        try:
            raw_bytes = base64.b64decode(data)
        except (ValueError, TypeError):
            logger.warning("Skipping image with undecodable base64 data")
            continue
        blocks.append({"image": {"format": image_format, "source": {"bytes": raw_bytes}}})
    if message:
        blocks.append({"text": message})
    return blocks


def _response_text(response: dict[str, Any]) -> str:
    output = response["output"]["message"]["content"]
    return "\n".join(block["text"] for block in output if "text" in block)


class ConverseAgent:
    """Runs turns against one Bedrock model via the Converse API."""

    def __init__(
        self, model_id: str, *, enable_prompt_cache: bool, client: Optional[Any] = None
    ) -> None:
        self._model_id = model_id
        self._enable_prompt_cache = enable_prompt_cache
        self._client = client

    def _bedrock(self) -> Any:
        if self._client is None:
            import boto3

            self._client = boto3.client("bedrock-runtime")
        return self._client

    def process(
        self,
        *,
        system_prompt: str,
        message: str,
        images: Optional[list[dict[str, Any]]] = None,
    ) -> str:
        """Run one conversational turn.

        Args:
            system_prompt: Persona plus memory context.
            message: The user's (redacted) message.
            images: Optional image attachments.

        Returns:
            The assistant's reply.

        Raises:
            RuntimeError: When the call fails or the response is unparseable.
        """
        content = build_user_content_blocks(message, images or [])
        if not content:
            content = [{"text": "(empty message)"}]
        try:
            response = self._bedrock().converse(
                modelId=self._model_id,
                system=build_system_blocks(
                    system_prompt, enable_prompt_cache=self._enable_prompt_cache
                ),
                messages=[{"role": "user", "content": content}],
                inferenceConfig={"maxTokens": _CHAT_MAX_TOKENS},
            )
            return _response_text(response)
        except Exception as exc:  # noqa: BLE001 — surface as an agent error.
            raise RuntimeError("Bedrock Converse call failed") from exc

    def compose_reminder(self, *, system_prompt: str, message: str) -> str:
        """Compose a scheduled reminder with a one-shot call.

        Args:
            system_prompt: Persona plus memory context.
            message: The cron instruction (see ``build_cron_nudge_prompt``).

        Returns:
            The reminder text (stripped).

        Raises:
            RuntimeError: When the call fails.
        """
        try:
            response = self._bedrock().converse(
                modelId=self._model_id,
                system=build_system_blocks(
                    system_prompt, enable_prompt_cache=self._enable_prompt_cache
                ),
                messages=[{"role": "user", "content": [{"text": message}]}],
                inferenceConfig={"maxTokens": _SHORT_MAX_TOKENS},
            )
            return _response_text(response).strip()
        except Exception as exc:  # noqa: BLE001
            raise RuntimeError("Bedrock reminder composition failed") from exc

    def extract_schedule_directives(
        self, *, user_message: str, assistant_reply: str, now_iso: str
    ) -> list[dict[str, str]]:
        """JSON-only second pass: the reminders the assistant agreed to.

        Never raises; failures yield ``[]``.
        """
        prompt = build_schedule_extraction_user_prompt(
            user_message=user_message, assistant_reply=assistant_reply, now_iso=now_iso
        )
        try:
            response = self._bedrock().converse(
                modelId=self._model_id,
                system=[{"text": SCHEDULE_EXTRACTION_SYSTEM_PROMPT}],
                messages=[{"role": "user", "content": [{"text": prompt}]}],
                inferenceConfig={"maxTokens": _SHORT_MAX_TOKENS},
            )
            raw = _response_text(response)
        except Exception:  # noqa: BLE001
            logger.exception("Schedule extraction pass failed; no reminder created")
            return []
        return parse_extracted_schedules(raw, now=datetime.now(timezone.utc))
