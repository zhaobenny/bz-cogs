from __future__ import annotations

import re
from typing import Any

import httpx
from openai import AsyncOpenAI
from openai.types.chat import (
    ChatCompletion,
    ChatCompletionMessage,
    ChatCompletionMessageParam,
    ChatCompletionMessageToolCall,
)
from redbot.core import Config

from aiuser.providers.llm.base import ChatStepResult, LLMProvider
from aiuser.providers.llm.openai_compatible.endpoints import (
    CompatEndpointKind,
    get_openai_compat_kind,
)

ASSISTANT_EXTRA_FIELD_NAMES = ("reasoning", "reasoning_details")

_OPENAI_EXCLUDED_TOKENS = frozenset(
    {
        "audio",
        "realtime",
        "live",
        "transcribe",
        "tts",
        "diarize",
        "image",
        "instruct",
        "moderation",
        "embedding",
        "whisper",
        "sora",
    }
)
_OPENAI_SECONDARY_TOKENS = frozenset(
    {"codex", "search", "research", "computer", "oss", "healthcare", "preview"}
)
_OPENAI_VARIANT_RANK = {
    "astra": 1,
    "sol": 2,
    "terra": 3,
    "mini": 4,
    "luna": 4,
    "nano": 5,
    "chat": 6,
    "latest": 6,
    "pro": 7,
    "max": 8,
}
_OPENAI_GPT_RE = re.compile(r"^(chat)?gpt[-_.]?(\d+)(?:\.(\d+))?(o)?(?:[-_](.*))?$")
_OPENAI_O_RE = re.compile(r"^o(\d+)(?:\.(\d+))?(?:[-_](.*))?$")
_OPENAI_DATE_RE = re.compile(
    r"(?:^|[-_])(?:\d{4}[-_]\d{2}[-_]\d{2}|(?:0[1-9]|1[0-2])(?:0[1-9]|[12]\d|3[01]))(?=$|[-_])"
)


def _is_openai_chat_model(model_id: str) -> bool:
    lowered = model_id.strip().lower()
    base = (
        lowered.split(":", 2)[1]
        if lowered.startswith("ft:") and ":" in lowered[3:]
        else lowered
    )
    if not base or ("gpt" not in base and not _OPENAI_O_RE.match(base)):
        return False
    return not _OPENAI_EXCLUDED_TOKENS.intersection(re.split(r"[-_:.]+", base))


def _openai_model_sort_key(model_id: str, created: int) -> tuple[Any, ...]:
    """Put stable versioned chat aliases first (newest/flagship first), rest newest-first."""
    lowered = model_id.strip().lower()
    if lowered.startswith("ft:") or _OPENAI_DATE_RE.search(lowered):
        return (1, 0, (), 0, -created, lowered)

    is_o = 0
    is_chatgpt = False
    if match := _OPENAI_GPT_RE.match(lowered):
        is_chatgpt = bool(match.group(1))
        tokens = [t for t in re.split(r"[-_]+", match.group(5) or "") if t]
        subgen = 2 if match.group(4) else (1 if "turbo" in tokens else 0)
        version: tuple[int, ...] = (
            int(match.group(2)),
            int(match.group(3) or 0),
            subgen,
        )
    elif match := _OPENAI_O_RE.match(lowered):
        is_o = 1
        tokens = [t for t in re.split(r"[-_]+", match.group(3) or "") if t]
        version = (int(match.group(1)), int(match.group(2) or 0), 0)
    else:
        return (1, 0, (), 0, -created, lowered)

    if _OPENAI_SECONDARY_TOKENS.intersection(tokens):
        return (1, 0, (), 0, -created, lowered)

    modifiers = [t for t in tokens if t != "turbo"]
    if is_chatgpt:
        rank = 6
    else:
        ranks = [
            _OPENAI_VARIANT_RANK[t] for t in modifiers if t in _OPENAI_VARIANT_RANK
        ]
        rank = min(ranks) if ranks else (0 if not modifiers else 9)

    return (0, is_o, tuple(-p for p in version), rank, -created, lowered)


def _sort_openai_models(raw_models: list[Any]) -> list[str]:
    deduped: dict[str, int] = {}
    for model in raw_models:
        model_id = getattr(model, "id", None)
        if not isinstance(model_id, str) or not _is_openai_chat_model(model_id):
            continue
        raw_created = getattr(model, "created", 0)
        created = (
            int(raw_created)
            if isinstance(raw_created, (int, float))
            and not isinstance(raw_created, bool)
            else 0
        )
        if model_id not in deduped or created > deduped[model_id]:
            deduped[model_id] = created
    return sorted(deduped, key=lambda mid: _openai_model_sort_key(mid, deduped[mid]))


def _resolve_compat_endpoint_kind(
    openai_client: AsyncOpenAI, endpoint_url: str | None = None
) -> CompatEndpointKind:
    raw_base_url = getattr(openai_client, "base_url", None)
    if isinstance(raw_base_url, (str, httpx.URL)) and str(raw_base_url).strip():
        return get_openai_compat_kind(str(raw_base_url).strip())
    return get_openai_compat_kind(endpoint_url)


async def list_openai_compat_models(
    openai_client: AsyncOpenAI, endpoint_url: str | None = None
) -> list[str]:
    endpoint_kind = _resolve_compat_endpoint_kind(openai_client, endpoint_url)
    if endpoint_kind is CompatEndpointKind.OPENROUTER:
        res = await openai_client.models.list(extra_query={"sort": "most-popular"})
    else:
        res = await openai_client.models.list()

    if endpoint_kind is CompatEndpointKind.OPENAI:
        return _sort_openai_models(list(res.data))

    if endpoint_kind is CompatEndpointKind.OPENROUTER:
        models = []
        for model in res.data:
            if not isinstance(model.id, str):
                continue
            model_id = model.id.lower()
            if ":batch" in model_id:
                continue
            arch = getattr(model, "architecture", None)
            output_modalities = (
                arch.get("output_modalities") if isinstance(arch, dict) else None
            )
            if isinstance(output_modalities, list) and output_modalities:
                if "text" not in output_modalities:
                    continue
                if any(
                    mod in model_id and mod in output_modalities
                    for mod in ("image", "audio", "video")
                ):
                    continue
            models.append(model.id)
        featured = []
        for prefix in ("openai/gpt", "anthropic/claude", "google/gemini"):
            family = list(
                dict.fromkeys(
                    model for model in models if model.lower().startswith(prefix)
                )
            )
            featured.extend(family[:3])
        featured.extend(model for model in models if model not in featured)
        return featured

    return [model.id for model in res.data if isinstance(model.id, str)]


class OpenAICompatibleProvider(LLMProvider):
    def __init__(self, config: Config, openai_client: AsyncOpenAI):
        super().__init__(config)
        self.openai_client = openai_client

    async def list_models(self) -> list[str]:
        return await list_openai_compat_models(
            self.openai_client, await self.config.custom_openai_endpoint()
        )

    async def create_chat_step(
        self,
        model: str,
        messages: list[ChatCompletionMessageParam],
        kwargs: dict[str, Any],
    ) -> ChatStepResult:
        request_kwargs = dict(kwargs)
        endpoint_kind = get_openai_compat_kind(
            await self.config.custom_openai_endpoint()
        )
        native_tools = request_kwargs.pop("native_tools", [])
        if endpoint_kind is CompatEndpointKind.OPENROUTER:
            tools = list(request_kwargs.get("tools", []))
            if "web_search" in native_tools:
                tools.append(
                    {
                        "type": "openrouter:web_search",
                        "parameters": {"engine": "auto"},
                    }
                )
            if "fetch_url" in native_tools:
                tools.append(
                    {"type": "openrouter:web_fetch", "parameters": {"engine": "auto"}}
                )
            if tools:
                request_kwargs["tools"] = tools
        response: ChatCompletion = await self.openai_client.chat.completions.create(
            model=model,
            messages=messages,
            **request_kwargs,
        )

        choices = response.choices or []
        if not choices:
            response_error = getattr(response, "error", None)
            if response_error is None:
                response_error = (getattr(response, "model_extra", None) or {}).get(
                    "error"
                )
            raise RuntimeError(
                "LLM response contained no choices"
                + (f": {response_error!r}" if response_error is not None else "")
            )

        choice = choices[0]
        if endpoint_kind is CompatEndpointKind.OPENROUTER:
            choice_error = getattr(choice, "error", None)
            if choice_error is not None:
                raise RuntimeError(
                    f"OpenRouter provider returned an error: {choice_error!r}"
                )

        message = choice.message
        tool_calls_raw = message.tool_calls
        tool_calls: list[ChatCompletionMessageToolCall] = (
            list(tool_calls_raw) if tool_calls_raw else []
        )
        assistant_extra_fields = self._get_assistant_extra_fields(message)
        return ChatStepResult(
            content=message.content,
            tool_calls=tool_calls,
            assistant_extra_fields=assistant_extra_fields,
            finish_reason=choice.finish_reason,
        )

    def _get_assistant_extra_fields(
        self, message: ChatCompletionMessage
    ) -> dict[str, Any]:
        extra_fields: dict[str, Any] = {}
        for field_name in ASSISTANT_EXTRA_FIELD_NAMES:
            value = getattr(message, field_name, None)
            if value is not None:
                extra_fields[field_name] = value
        return extra_fields
