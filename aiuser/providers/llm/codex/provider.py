from __future__ import annotations

import json
import logging
from typing import Any

import httpx
from openai.types.chat import ChatCompletionMessageParam, ChatCompletionMessageToolCall
from redbot.core.bot import Red

from aiuser.providers.llm.base import ChatStepResult, LLMProvider
from aiuser.providers.llm.codex.chatgpt import RESOURCE, fetch_codex_models, valid
from aiuser.providers.llm.responses_codec import (
    build_function_call_items,
    build_function_tools,
    convert_message_content,
    parse_output_items,
    stringify_content,
)

logger = logging.getLogger("red.bz_cogs.aiuser.providers.llm")

CODEX_CONTEXT_PREFIX = "Additional system context:\n"
CONTEXT_SYSTEM_NAMES = ("memory", "summary")
_CODEX_SUPPORTED_KWARGS = frozenset(
    {
        "extra_body",
        "instructions",
        "tools",
        "max_output_tokens",
        "max_tokens",
        "temperature",
        "top_p",
        "reasoning",
    }
)


def _first_system_message_index(messages: list[dict[str, Any]]) -> int | None:
    """Index of the persona system prompt, skipping tagged context system messages."""
    fallback_index: int | None = None
    for index, message in enumerate(messages):
        if message.get("role") != "system":
            continue
        if fallback_index is None:
            fallback_index = index
        if message.get("name") not in CONTEXT_SYSTEM_NAMES:
            return index
    return fallback_index


def build_codex_instructions(
    messages: list[dict[str, Any]], kwargs: dict[str, Any]
) -> str:
    sections: list[str] = []
    first_system_index = _first_system_message_index(messages)

    extra_body = kwargs.get("extra_body")
    for raw in (
        kwargs.get("instructions"),
        extra_body.get("instructions") if isinstance(extra_body, dict) else None,
    ):
        if isinstance(raw, str) and raw.strip():
            sections.append(raw.strip())

    for index, message in enumerate(messages):
        if message.get("role") == "developer" or index == first_system_index:
            content = stringify_content(message.get("content"))
            if content:
                sections.append(content)

    return "\n\n".join(sections).strip()


def build_codex_input(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    first_system_index = _first_system_message_index(messages)

    for index, message in enumerate(messages):
        role = message.get("role")
        content = message.get("content")

        if role == "tool":
            tool_call_id = message.get("tool_call_id")
            if tool_call_id:
                items.append(
                    {
                        "type": "function_call_output",
                        "call_id": str(tool_call_id),
                        "output": str(content or ""),
                    }
                )
            continue

        if role == "system":
            if index == first_system_index:
                continue
            text = stringify_content(content)
            if text:
                items.append(
                    {
                        "type": "message",
                        "role": "user",
                        "content": f"{CODEX_CONTEXT_PREFIX}{text}",
                    }
                )
            continue

        if role not in {"user", "assistant"}:
            continue

        message_content = convert_message_content(content, strip_str=True)
        if message_content:
            items.append({"type": "message", "role": role, "content": message_content})

        if role == "assistant":
            items.extend(
                build_function_call_items(
                    message.get("tool_calls"),
                    namespace="aiuser",
                    start_index=index,
                )
            )

    return items


def build_codex_payload(
    model: str, messages: list[dict[str, Any]], kwargs: dict[str, Any]
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "model": model,
        "instructions": build_codex_instructions(messages, kwargs),
        "input": build_codex_input(messages),
        "store": False,
        "stream": True,
    }

    if kwargs.get("tools"):
        tools = build_function_tools(kwargs["tools"])
        if tools:
            payload["tools"] = [
                {
                    "type": "namespace",
                    "name": "aiuser",
                    "description": "Tools available to aiuser",
                    "tools": tools,
                }
            ]

    if "reasoning" in kwargs:
        payload["reasoning"] = kwargs["reasoning"]

    unsupported_keys = sorted(
        key for key in kwargs if key not in _CODEX_SUPPORTED_KWARGS
    )
    if unsupported_keys:
        logger.debug("Ignoring unsupported Codex request kwargs: %s", unsupported_keys)

    return payload


def parse_codex_response(
    data: dict[str, Any],
) -> tuple[str | None, list[ChatCompletionMessageToolCall]]:
    text_chunks, tool_calls = parse_output_items(
        data.get("output", []), assistant_only=True
    )
    if not text_chunks and data.get("output_text"):
        text_chunks.append(data["output_text"])

    content = "\n".join(chunk for chunk in text_chunks if chunk).strip() or None
    if content is None and not tool_calls:
        output_types = [
            item.get("type")
            for item in data.get("output", [])
            if isinstance(item, dict)
        ]
        logger.warning(
            "Codex response completed without content or function calls "
            "(id=%s status=%s output_types=%s incomplete_details=%s)",
            data.get("id"),
            data.get("status"),
            output_types,
            data.get("incomplete_details"),
        )
    return content, tool_calls


async def parse_codex_stream_response(
    response: httpx.Response,
) -> tuple[str | None, list[ChatCompletionMessageToolCall]]:
    event_name: str | None = None
    data_lines: list[str] = []
    completed_payload: dict[str, Any] | None = None
    output_items: dict[int, dict[str, Any]] = {}
    output_text: dict[int, str] = {}

    async for line in response.aiter_lines():
        if line:
            if line.startswith("event: "):
                event_name = line[7:].strip()
            elif line.startswith("data: "):
                data_lines.append(line[6:])
            continue

        if event_name and data_lines:
            payload_text = "\n".join(data_lines).strip()
            decoded = None
            if payload_text and payload_text != "[DONE]":
                try:
                    decoded = json.loads(payload_text)
                except ValueError:
                    pass

            if isinstance(decoded, dict):
                output_index = decoded.get("output_index")
                if event_name == "response.output_item.done":
                    item = decoded.get("item")
                    if isinstance(item, dict) and isinstance(output_index, int):
                        output_items[output_index] = item
                elif event_name == "response.output_text.done":
                    text = decoded.get("text")
                    if isinstance(output_index, int) and isinstance(text, str):
                        output_text[output_index] = text
                elif event_name == "response.completed":
                    completed_payload = decoded.get("response") or decoded
                    break
        event_name = None
        data_lines = []

    if completed_payload is None:
        raise ValueError("Codex stream ended without response.completed payload")

    if not completed_payload.get("output"):
        output = [
            item for _, item in sorted(output_items.items()) if isinstance(item, dict)
        ]
        for output_index, text in output_text.items():
            if output_index not in output_items:
                output.append(
                    {
                        "type": "message",
                        "role": "assistant",
                        "content": [{"type": "output_text", "text": text}],
                    }
                )
        if output:
            completed_payload = {**completed_payload, "output": output}

    return parse_codex_response(completed_payload)


class CodexProvider(LLMProvider):
    def __init__(self, config, bot: Red):
        super().__init__(config)
        self.bot = bot

    async def list_models(self) -> list[str]:
        async with httpx.AsyncClient(timeout=30) as client:
            oauth = await valid(self.bot, client)
            return await fetch_codex_models(client, oauth["access"])

    async def create_chat_step(
        self,
        model: str,
        messages: list[ChatCompletionMessageParam],
        kwargs: dict[str, Any],
    ) -> ChatStepResult:
        timeout = await self.config.openai_endpoint_request_timeout()
        payload = build_codex_payload(model, messages, kwargs)
        if not payload["input"]:
            logger.debug(
                "Skipping Codex request because no input items were built from context"
            )
            return ChatStepResult(content=None, tool_calls=[])

        async with httpx.AsyncClient(timeout=timeout) as client:
            oauth = await valid(self.bot, client)
            for attempt in range(2):
                async with client.stream(
                    "POST",
                    RESOURCE + "/responses",
                    json=payload,
                    headers={"Authorization": f"Bearer {oauth['access']}"},
                ) as response:
                    if response.status_code == 401 and attempt == 0:
                        logger.warning(
                            "Codex request unauthorized, forcing token refresh"
                        )
                        await response.aread()
                        oauth = await valid(self.bot, client, force=True)
                        continue

                    if not response.is_success:
                        body = (await response.aread()).decode(errors="replace")
                        logger.error(
                            "Codex request failed with status %s: %s",
                            response.status_code,
                            body[:500],
                        )
                        response.raise_for_status()

                    content, tool_calls = await parse_codex_stream_response(response)
                    return ChatStepResult(content=content, tool_calls=tool_calls)

        return ChatStepResult(content=None, tool_calls=[])
