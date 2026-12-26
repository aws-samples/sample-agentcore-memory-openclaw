"""Model adapter: a Strands agent on Amazon Bedrock.

Each chat turn runs a fresh Strands ``Agent`` seeded with the session's recent
history (from AgentCore Memory) and that turn's tools. The agent object is
throwaway; the conversation lives in AgentCore Memory, so any runtime instance
can serve any turn.

No temperature/top_p: left at the model defaults, which keeps models swappable.
"""

from __future__ import annotations

import base64
import copy
import logging
from typing import Any, Optional

from strands import Agent as StrandsAgentCore
from strands.models import BedrockModel
from strands.models.model import CacheConfig

from .config import CHAT_MAX_TOKENS, REMINDER_MAX_TOKENS

logger = logging.getLogger("gp_agent.bedrock")

# Supported attachment media types -> Converse image.format.
IMAGE_FORMAT_BY_MEDIA_TYPE = {
    "image/jpeg": "jpeg",
    "image/jpg": "jpeg",
    "image/png": "png",
    "image/gif": "gif",
    "image/webp": "webp",
}


def build_user_content_blocks(message: str, images: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Build user content: image blocks, then the text block.

    Images are ``{"data": <base64>, "media_type": <mime>}``; unsupported or
    undecodable ones are skipped.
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


def final_text(message: Optional[dict[str, Any]]) -> str:
    """Join the text blocks of the agent's final message."""
    content = (message or {}).get("content") or []
    return "\n".join(b["text"].strip() for b in content if isinstance(b, dict) and b.get("text", "").strip())


class StrandsAgent:
    """Runs chat turns (with tools) and reminder compositions (without)."""

    def __init__(self, model_id: str, *, enable_prompt_cache: bool = True) -> None:
        cache = {"cache_config": CacheConfig(strategy="auto")} if enable_prompt_cache else {}
        self._chat_model = BedrockModel(model_id=model_id, max_tokens=CHAT_MAX_TOKENS, **cache)
        # Not cached: each prompt is sent once, so storing it would only cost extra.
        self._reminder_model = BedrockModel(model_id=model_id, max_tokens=REMINDER_MAX_TOKENS)

    def chat(
        self,
        *,
        system_prompt: str,
        history: list[dict[str, Any]],
        message: str,
        images: Optional[list[dict[str, Any]]] = None,
        tools: Optional[list[Any]] = None,
    ) -> str:
        agent = StrandsAgentCore(
            model=self._chat_model,
            system_prompt=system_prompt,
            messages=copy.deepcopy(history),
            tools=tools or [],
            callback_handler=None,  # no streaming to stdout (could leak content to logs)
        )
        result = agent(build_user_content_blocks(message, images or []))
        return final_text(result.message)

    def compose_reminder(self, *, system_prompt: str, message: str) -> str:
        agent = StrandsAgentCore(
            model=self._reminder_model, system_prompt=system_prompt, tools=[], callback_handler=None
        )
        return final_text(agent(message).message)
