from __future__ import annotations

from typing import Any

from openai.types.chat import ChatCompletionMessageToolCall


def _attr_or_key(obj: Any, key: str, default: Any = None) -> Any:
    value = obj.get(key) if isinstance(obj, dict) else getattr(obj, key, None)
    return default if value is None else value


def convert_message_content(
    content: str | list[Any] | None, *, strip_str: bool = False
) -> str | list[dict[str, Any]] | None:
    if isinstance(content, str):
        return (content.strip() or None) if strip_str else content

    parts: list[dict[str, Any]] = []
    for item in content or []:
        if not isinstance(item, dict):
            continue
        item_type = item.get("type")
        if item_type == "text":
            parts.append({"type": "input_text", "text": item.get("text", "")})
        elif item_type == "image_url":
            image = item.get("image_url") or {}
            url = (image.get("url") or "").strip()
            if not url:
                continue
            part: dict[str, Any] = {"type": "input_image", "image_url": url}
            if image.get("detail"):
                part["detail"] = image["detail"]
            parts.append(part)

    if not parts:
        return None
    if len(parts) == 1 and parts[0]["type"] == "input_text":
        return parts[0]["text"]
    return parts


def stringify_content(content: str | list[Any] | None) -> str:
    if isinstance(content, str):
        return content.strip()
    chunks = [
        text.strip()
        for item in content or []
        if isinstance(item, dict)
        and isinstance(text := item.get("text"), str)
        and text.strip()
    ]
    return "\n".join(chunks).strip()


def build_function_tools(
    tools: list[dict[str, Any]], *, include_strict: bool = False
) -> list[dict[str, Any]]:
    converted: list[dict[str, Any]] = []
    for tool in tools:
        if tool.get("type") != "function":
            continue
        function = tool.get("function") or {}
        if not function.get("name"):
            continue
        entry: dict[str, Any] = {
            "type": "function",
            "name": function["name"],
            "description": function.get("description", ""),
            "parameters": function.get("parameters", {"type": "object"}),
        }
        if include_strict:
            entry["strict"] = function.get("strict", False)
        converted.append(entry)
    return converted


def build_function_call_items(
    tool_calls: Any,
    *,
    namespace: str | None = None,
    start_index: int | None = None,
) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    for offset, tool_call in enumerate(tool_calls or []):
        function = _attr_or_key(tool_call, "function", {}) or {}
        name = _attr_or_key(function, "name")
        if not name:
            continue
        fallback_id = (
            "call_unknown" if start_index is None else f"call_{start_index + offset}"
        )
        item: dict[str, Any] = {
            "type": "function_call",
            "call_id": _attr_or_key(tool_call, "id") or fallback_id,
            "name": name,
            "arguments": _attr_or_key(function, "arguments") or "{}",
        }
        if namespace:
            item["namespace"] = namespace
        items.append(item)
    return items


def parse_output_items(
    output: list[dict[str, Any]],
    *,
    assistant_only: bool = False,
    include_refusal: bool = False,
) -> tuple[list[str], list[ChatCompletionMessageToolCall]]:
    text_chunks: list[str] = []
    tool_calls: list[ChatCompletionMessageToolCall] = []
    text_fields = (
        {"output_text": "text", "refusal": "refusal"}
        if include_refusal
        else {"output_text": "text"}
    )

    for item in output:
        item_type = item.get("type")
        if item_type == "function_call" and item.get("name"):
            tool_calls.append(
                ChatCompletionMessageToolCall(
                    id=item.get("call_id") or item.get("id") or "call_unknown",
                    type="function",
                    function={
                        "name": item["name"],
                        "arguments": item.get("arguments") or "{}",
                    },
                )
            )
        elif item_type == "message" and (
            not assistant_only or item.get("role") == "assistant"
        ):
            for part in item.get("content", []):
                field = text_fields.get(part.get("type"))
                if field and part.get(field):
                    text_chunks.append(part[field])

    return text_chunks, tool_calls
