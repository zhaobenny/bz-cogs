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
_OPENAI_SPECIALIZED_TOKENS = frozenset(
    {"codex", "search", "research", "computer", "oss", "healthcare"}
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
_OPENAI_ISO_DATE_RE = re.compile(r"(?:^|[-_])(\d{4})[-_](\d{2})[-_](\d{2})(?=$|[-_])")
_OPENAI_LEGACY_DATE_RE = re.compile(
    r"(?:^|[-_])(0[1-9]|1[0-2])(0[1-9]|[12]\d|3[01])(?=$|[-_])"
)


def _openai_base_id(lowered: str) -> tuple[str, bool]:
    if not lowered.startswith("ft:"):
        return lowered, False
    parts = lowered.split(":", 2)
    return (parts[1] if len(parts) >= 2 else lowered[3:]), True


def _is_openai_chat_model(model_id: str) -> bool:
    base_id, _ = _openai_base_id(model_id.strip().lower())
    if not base_id or ("gpt" not in base_id and not _OPENAI_O_RE.match(base_id)):
        return False
    return not _OPENAI_EXCLUDED_TOKENS.intersection(re.split(r"[-_:.]+", base_id))


def _openai_model_sort_key(model_id: str, created: int) -> tuple[Any, ...]:
    """Rank OpenAI chat models: stable aliases, previews, specialized, fallback, snapshots, fine-tunes."""
    lowered = model_id.strip().lower()
    base_id, is_finetune = _openai_base_id(lowered)

    is_snapshot = False
    snapshot_date = (0, 0, 0)
    unpinned = base_id
    if iso := _OPENAI_ISO_DATE_RE.search(unpinned):
        is_snapshot = True
        snapshot_date = (int(iso.group(1)), int(iso.group(2)), int(iso.group(3)))
        unpinned = (unpinned[: iso.start()] + unpinned[iso.end() :]).strip("-_")
    elif legacy := _OPENAI_LEGACY_DATE_RE.search(unpinned):
        is_snapshot = True
        unpinned = (unpinned[: legacy.start()] + unpinned[legacy.end() :]).strip("-_")

    is_chatgpt = False
    is_o = 0
    if match := _OPENAI_GPT_RE.match(unpinned):
        is_chatgpt = bool(match.group(1))
        rest_tokens = [t for t in re.split(r"[-_]+", match.group(5) or "") if t]
        subgen = 2 if match.group(4) else (1 if "turbo" in rest_tokens else 0)
        version: tuple[int, ...] = (
            int(match.group(2)),
            int(match.group(3) or 0),
            subgen,
        )
    elif match := _OPENAI_O_RE.match(unpinned):
        is_o = 1
        rest_tokens = [t for t in re.split(r"[-_]+", match.group(3) or "") if t]
        version = (int(match.group(1)), int(match.group(2) or 0), 0)
    else:
        rest_tokens = [t for t in re.split(r"[-_]+", unpinned) if t]
        version = ()

    is_specialized = bool(_OPENAI_SPECIALIZED_TOKENS.intersection(rest_tokens))
    is_preview = "preview" in rest_tokens
    if is_finetune:
        tier = 5
    elif is_snapshot:
        tier = 4
    elif is_specialized:
        tier = 2
    elif not version:
        tier = 3
    elif is_preview:
        tier = 1
    else:
        tier = 0

    if tier in (3, 5):
        return (tier, 0, 0, (), 0, (), -created, lowered)

    modifiers = [
        t
        for t in rest_tokens
        if t not in _OPENAI_SPECIALIZED_TOKENS
        and t not in {"api", "deep", "use", "turbo", "preview"}
    ]
    if is_chatgpt:
        size_rank = 6
    else:
        ranks = [
            _OPENAI_VARIANT_RANK[t] for t in modifiers if t in _OPENAI_VARIANT_RANK
        ]
        size_rank = min(ranks) if ranks else (0 if not modifiers else 9)

    return (
        tier,
        int(tier == 4 and is_specialized),
        is_o,
        tuple(-part for part in version),
        size_rank,
        tuple(-part for part in snapshot_date),
        -created,
        lowered,
    )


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
