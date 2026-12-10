from __future__ import annotations

import json
from typing import Any

import discord

from aiuser.config.constants import RANDOM_MESSAGE_TASK_RETRY_SECONDS
from aiuser.config.defaults import DEFAULT_STT_PROVIDER
from aiuser.functions import names as tool_names
from aiuser.providers.decision import (
    resolve_decision_provider,
    resolve_decision_provider_name,
)
from aiuser.providers.llm.codex.chatgpt import CODEX_ENDPOINT_MODE
from aiuser.providers.llm.openai_compatible.endpoints import (
    CompatEndpointKind,
    get_openai_compat_kind,
)
from aiuser.providers.speech.stt import DEFAULT_MODELS as STT_DEFAULT_MODELS
from aiuser.types.enums import ReplyMode

_MAX_MODEL_LENGTH = 80
_MAX_PROVIDER_LENGTH = 40
_MAX_DETAIL_LENGTH = 30
_MAX_CHANNELS_PREVIEW = 8
_MAX_CHANNELS_LENGTH = 400
_MAX_ALLOWLIST_PREVIEW = 5
_MAX_ALLOWLIST_LINE_LENGTH = 300
_MAX_IGNORE_REGEX_LENGTH = 80
_MAX_PARAMETERS_LENGTH = 900

_DISCORD_DESCRIPTION_LIMIT = 4096
_DISCORD_FIELD_VALUE_LIMIT = 1024
_DISCORD_FOOTER_LIMIT = 2048
_DISCORD_EMBED_TOTAL_LIMIT = 6000

_PROVIDER_DISPLAY_NAMES = {
    "openai": "OpenAI",
    "openrouter": "OpenRouter",
    "typesafe": "TypeSafe",
    "deepgram": "Deepgram",
    "groq": "Groq",
    "local": "Local",
}


def _state_label(enabled: bool) -> str:
    return "**On**" if enabled else "Off"


def _clamp_text(text: str, max_length: int) -> str:
    if len(text) <= max_length:
        return text
    if max_length <= 3:
        return text[:max_length]
    return text[: max_length - 3].rstrip() + "..."


def _format_plain_value(value: str, max_length: int) -> str:
    cleaned = discord.utils.escape_markdown(str(value).replace("\n", " ").strip())
    return _clamp_text(cleaned, max_length)


def _format_provider_name(name: str) -> str:
    normalized = str(name).strip().lower()
    if normalized in _PROVIDER_DISPLAY_NAMES:
        return _PROVIDER_DISPLAY_NAMES[normalized]
    return _format_plain_value(name, _MAX_PROVIDER_LENGTH)


def _format_inline_code(value: str, max_length: int | None = None) -> str:
    text = str(value).replace("\n", " ")

    def wrap(raw: str) -> str:
        if "`" in raw:
            escaped = raw.replace("``", "`\u200b`")
            pad = " " if escaped.startswith("`") or escaped.endswith("`") else ""
            return f"``{pad}{escaped}{pad}``"
        return f"`{raw}`"

    rendered = wrap(text)
    if max_length is None or len(rendered) <= max_length:
        return rendered

    # Reserve room for delimiters, optional padding, and ellipsis while keeping
    # the final rendered code span strictly within max_length.
    budget = max(1, max_length - 6)
    while budget > 0:
        candidate = text[:budget].rstrip() + "..."
        rendered = wrap(candidate)
        if len(rendered) <= max_length:
            return rendered
        budget -= max(1, len(rendered) - max_length)
    return _clamp_text(rendered, max_length)


def _format_percent(fraction: float) -> str:
    formatted = f"{fraction * 100:.2f}".rstrip("0").rstrip(".")
    return f"{formatted}%"


def _format_megabytes(size_bytes: float) -> str:
    formatted = f"{size_bytes / (1024 * 1024):.2f}".rstrip("0").rstrip(".")
    return f"{formatted} MB"


def _format_duration(seconds: float) -> str:
    total = max(0, round(seconds))
    if total == 0:
        return "0s"
    parts: list[str] = []
    for unit_seconds, suffix in (
        (86400, "d"),
        (3600, "h"),
        (60, "m"),
        (1, "s"),
    ):
        value, total = divmod(total, unit_seconds)
        if value:
            parts.append(f"{value}{suffix}")
    return " ".join(parts)


def _format_endpoint(endpoint_url: str) -> str:
    if endpoint_url == CODEX_ENDPOINT_MODE:
        return "OpenAI via Codex"
    if get_openai_compat_kind(endpoint_url) is CompatEndpointKind.OPENROUTER:
        return "OpenRouter"
    if endpoint_url:
        return "Custom endpoint"
    return "OpenAI"


def _join_bounded(
    items: list[str],
    *,
    max_items: int,
    max_length: int,
    overflow_hint: str = "",
    sep: str = " ",
) -> tuple[str, bool]:
    if not items:
        return "None", False

    def make_suffix(remaining: int) -> str:
        if overflow_hint:
            return f" (+{remaining} more · {overflow_hint})"
        return f" (+{remaining} more)"

    kept: list[str] = []
    current_length = 0
    for index, item in enumerate(items):
        remaining = len(items) - index
        if len(kept) >= max_items:
            return f"{sep.join(kept)}{make_suffix(remaining)}", True
        projected = current_length + (len(sep) if kept else 0) + len(item)
        next_remaining = remaining - 1
        reserved = len(make_suffix(next_remaining)) if next_remaining > 0 else 0
        if kept and projected + reserved > max_length:
            return f"{sep.join(kept)}{make_suffix(remaining)}", True
        if not kept and projected + reserved > max_length:
            item_budget = max(8, max_length - reserved)
            kept.append(_clamp_text(item, item_budget))
            if next_remaining > 0:
                return f"{kept[0]}{make_suffix(next_remaining)}", True
            return kept[0], True
        kept.append(item)
        current_length = projected
    return sep.join(kept), False


def _format_channels(guild: discord.Guild, whitelist: list[int], prefix: str) -> str:
    if not whitelist:
        add_cmd = _format_inline_code(
            f"{prefix}aiuser channels add #channel", max_length=70
        )
        return f"None. Bot owner: {add_cmd}"
    channels = [
        channel.mention
        if (channel := guild.get_channel_or_thread(channel_id))
        else f"Unknown channel ({_format_inline_code(str(channel_id), max_length=32)})"
        for channel_id in whitelist
    ]
    list_cmd = _format_inline_code(f"{prefix}aiuser channels list", max_length=60)
    rendered, _ = _join_bounded(
        channels,
        max_items=_MAX_CHANNELS_PREVIEW,
        max_length=_MAX_CHANNELS_LENGTH,
        overflow_hint=f"Admins: {list_cmd}",
    )
    return rendered


_TOOL_TOGGLE_GROUPS: tuple[tuple[str, ...], ...] = (
    (tool_names.SEARCH_WEB,),
    (tool_names.OPEN_URL,),
    (tool_names.IMAGE_REQUEST,),
    (tool_names.VOICE_REQUEST,),
    (tool_names.GET_WEATHER,),
    (tool_names.IS_DAYTIME,),
    (tool_names.ASK_WOLFRAM_ALPHA,),
    (tool_names.RUN_PYTHON_CODE,),
    (tool_names.READ_MEMORY, tool_names.SAVE_MEMORY),
    (tool_names.ADD_REACTION,),
    (tool_names.GET_DISCORD_INFO,),
    (tool_names.DO_NOT_RESPOND,),
)


def _format_tools(config: dict[str, Any], glob_config: dict[str, Any]) -> str:
    enabled_set = set(config.get("function_calling_functions") or [])
    tool_count = sum(
        1 for group in _TOOL_TOGGLE_GROUPS if any(name in enabled_set for name in group)
    )
    total_tools = len(_TOOL_TOGGLE_GROUPS)

    configured_mcp = set((glob_config.get("mcp_servers") or {}).keys())
    mcp_count = len(
        {
            server
            for server in (config.get("mcp_enabled_servers") or [])
            if server in configured_mcp
        }
    )

    if not config.get("function_calling"):
        saved_parts: list[str] = []
        if tool_count:
            saved_parts.append(f"{tool_count}/{total_tools}")
        if mcp_count:
            saved_parts.append(f"{mcp_count} MCP")
        if saved_parts:
            return f"Paused ({', '.join(saved_parts)})"
        return "Off"

    if tool_count and mcp_count:
        return f"**{tool_count}/{total_tools}**, {mcp_count} MCP"
    if tool_count:
        return f"**{tool_count}/{total_tools}**"
    if mcp_count:
        return f"**On**, {mcp_count} MCP"
    return "**On**, none selected"


def _format_media_lines(config: dict[str, Any]) -> str:
    if config.get("scan_images"):
        image_model = config.get("scan_images_model")
        model_label = (
            _format_inline_code(image_model, max_length=_MAX_MODEL_LENGTH)
            if image_model
            else "chat model"
        )
        detail = _format_plain_value(
            config.get("scan_images_detail", "low"), _MAX_DETAIL_LENGTH
        )
        max_size = _format_megabytes(config.get("max_image_size", 0))
        images_line = (
            f"Images: **On** · {model_label} · {detail} detail · max {max_size}"
        )
    else:
        images_line = "Images: Off"

    if config.get("scan_audio"):
        stt_provider = (
            config.get("scan_audio_provider") or DEFAULT_STT_PROVIDER
        ).lower()
        stt_model = config.get("scan_audio_model") or STT_DEFAULT_MODELS.get(
            stt_provider
        )
        provider_label = _format_provider_name(stt_provider)
        if stt_model:
            model_code = _format_inline_code(stt_model, max_length=_MAX_MODEL_LENGTH)
            audio_target = f"{model_code} on {provider_label}"
        else:
            audio_target = provider_label
        max_duration = _format_duration(config.get("max_audio_duration", 0))
        audio_line = f"Audio: **On** · {audio_target} · max {max_duration}"
    else:
        audio_line = "Audio: Off"

    return _clamp_text(f"{images_line}\n{audio_line}", _DISCORD_FIELD_VALUE_LIMIT)


def _format_parameters_field(raw_parameters: Any, prefix: str) -> str | None:
    if not raw_parameters:
        return None
    params_cmd = _format_inline_code(
        f"{prefix}aiuser response parameters", max_length=60
    )
    set_cmd = _format_inline_code(
        f"{prefix}aiuser response parameters set", max_length=64
    )
    try:
        parsed = json.loads(raw_parameters)
    except (TypeError, json.JSONDecodeError):
        return _clamp_text(
            f"Invalid JSON stored. Bot owner: {set_cmd} or `clear`.",
            _DISCORD_FIELD_VALUE_LIMIT,
        )
    if not isinstance(parsed, dict):
        return _clamp_text(
            f"Invalid parameters stored (expected a JSON object). Bot owner: {set_cmd} or `clear`.",
            _DISCORD_FIELD_VALUE_LIMIT,
        )
    if not parsed:
        return None

    formatted = json.dumps(parsed, indent=2).replace("```", "``\u200b`")
    if len(formatted) <= _MAX_PARAMETERS_LENGTH:
        return f"```json\n{formatted}\n```"
    note = f"\nBot owner: {params_cmd} to view all."
    budget = max(
        32, _DISCORD_FIELD_VALUE_LIMIT - len(note) - len("```json\n\n...\n```")
    )
    preview = formatted[:budget].rstrip() + "\n..."
    return _clamp_text(f"```json\n{preview}\n```{note}", _DISCORD_FIELD_VALUE_LIMIT)


def _enforce_embed_limits(embed: discord.Embed) -> discord.Embed:
    if embed.description and len(embed.description) > _DISCORD_DESCRIPTION_LIMIT:
        embed.description = _clamp_text(embed.description, _DISCORD_DESCRIPTION_LIMIT)

    for index, field in enumerate(list(embed.fields)):
        if len(field.value) > _DISCORD_FIELD_VALUE_LIMIT:
            embed.set_field_at(
                index,
                name=field.name,
                value=_clamp_text(field.value, _DISCORD_FIELD_VALUE_LIMIT),
                inline=field.inline,
            )

    if embed.footer.text and len(embed.footer.text) > _DISCORD_FOOTER_LIMIT:
        embed.set_footer(text=_clamp_text(embed.footer.text, _DISCORD_FOOTER_LIMIT))

    if len(embed) > _DISCORD_EMBED_TOTAL_LIMIT:
        overflow = len(embed) - _DISCORD_EMBED_TOTAL_LIMIT
        for index in range(len(embed.fields) - 1, -1, -1):
            if overflow <= 0:
                break
            field = embed.fields[index]
            reducible = max(0, len(field.value) - 32)
            if not reducible:
                continue
            cut = min(overflow, reducible)
            embed.set_field_at(
                index,
                name=field.name,
                value=_clamp_text(field.value, len(field.value) - cut),
                inline=field.inline,
            )
            overflow -= cut

    return embed


async def _format_decision_mode_lines(services: Any, prefix: str) -> list[str]:
    resolved = await resolve_decision_provider(services) if services else None
    if resolved is not None:
        dec_provider, dec_model = resolved
        model_code = _format_inline_code(dec_model, max_length=_MAX_MODEL_LENGTH)
        provider_label = _format_provider_name(dec_provider.name)
        return [f"Mode: Decision, judged by {model_code} on {provider_label}"]

    provider_name = await resolve_decision_provider_name(services) if services else None
    if provider_name:
        fix_cmd = _format_inline_code(
            f"{prefix}set api {provider_name} api_key,VALUE", max_length=90
        )
    else:
        fix_cmd = _format_inline_code(
            f"{prefix}aiuserowner decision provider set <openrouter|openai|typesafe>",
            max_length=100,
        )
    return [
        "Mode: Decision · :warning: Backend missing (only replies to triggers)",
        f"Bot owner: {fix_cmd}",
    ]


async def build_status_embed(
    *,
    ctx: Any,
    services: Any,
    version: str,
    config: dict[str, Any],
    glob_config: dict[str, Any],
    default_model: str,
    whitelist: list[int],
    color: discord.Color,
) -> discord.Embed:
    prefix = ctx.clean_prefix
    guild_model = config.get("model")
    active_model = guild_model or default_model
    model_text = _format_inline_code(active_model, max_length=_MAX_MODEL_LENGTH)
    if not guild_model:
        model_text = f"{model_text} (bot default)"

    endpoint_url = str(glob_config.get("custom_openai_endpoint") or "")
    endpoint_text = _format_endpoint(endpoint_url)
    channels_text = _format_channels(ctx.guild, whitelist, prefix)

    embed = discord.Embed(
        title="AI User settings",
        description=(
            f"**Model:** {model_text} · {endpoint_text}\n**Channels:** {channels_text}"
        ),
        color=color,
    )

    reply_mode = ReplyMode.from_raw(config.get("reply_mode"))
    if reply_mode is ReplyMode.DECISION:
        reply_lines = await _format_decision_mode_lines(services, prefix)
    else:
        reply_chance = _format_percent(config.get("reply_percent", 0))
        reply_lines = [f"Mode: Chance · {reply_chance}"]

    mentions_state = _state_label(bool(config.get("reply_to_mentions_replies")))
    if config.get("random_messages_enabled"):
        random_chance = _format_percent(config.get("random_messages_percent", 0))
        random_interval = _format_duration(RANDOM_MESSAGE_TASK_RETRY_SECONDS)
        random_text = (
            f"**On** ({random_interval} checks, {random_chance} chance when eligible)"
        )
    else:
        random_text = "Off"

    reply_lines.extend(
        [
            f"Always reply to mentions/replies: {mentions_state}",
            f"Random messages: {random_text}",
            "*Server-wide. Channel, role, and member overrides can differ.*",
        ]
    )
    embed.add_field(
        name="Replies",
        value="\n".join(reply_lines),
        inline=False,
    )

    backread = config.get("messages_backread", 0)
    message_word = "message" if backread == 1 else "messages"
    gap_text = _format_duration(config.get("messages_backread_seconds", 0))
    compaction_state = _state_label(bool(config.get("compaction_enabled", False)))
    memory_state = _state_label(bool(config.get("query_memories")))
    tools_text = _format_tools(config, glob_config)

    embed.add_field(
        name="Context & features",
        value=(
            f"History: `{backread}` {message_word}, cut at `{gap_text}` gaps\n"
            f"Compaction: {compaction_state} · Memory: {memory_state}\n"
            f"Tools: {tools_text}"
        ),
        inline=False,
    )

    embed.add_field(
        name="Media",
        value=_format_media_lines(config),
        inline=False,
    )

    optin_label = "Automatic" if config.get("optin_by_default") else "Required"
    forget_state = _state_label(bool(config.get("public_forget")))
    members_whitelist = config.get("members_whitelist") or []
    roles_whitelist = config.get("roles_whitelist") or []
    allowlist_lines: list[str] = []
    if members_whitelist or roles_whitelist:
        allowlist_lines.append("Trigger allowlist: **On**")
        allowlist_truncated = False
        if members_whitelist:
            members, truncated = _join_bounded(
                [f"<@{member_id}>" for member_id in members_whitelist],
                max_items=_MAX_ALLOWLIST_PREVIEW,
                max_length=_MAX_ALLOWLIST_LINE_LENGTH,
            )
            allowlist_truncated = allowlist_truncated or truncated
            allowlist_lines.append(f"Allowed members: {members}")
        if roles_whitelist:
            roles, truncated = _join_bounded(
                [f"<@&{role_id}>" for role_id in roles_whitelist],
                max_items=_MAX_ALLOWLIST_PREVIEW,
                max_length=_MAX_ALLOWLIST_LINE_LENGTH,
            )
            allowlist_truncated = allowlist_truncated or truncated
            allowlist_lines.append(f"Allowed roles: {roles}")
        if allowlist_truncated:
            allowlist_cmd = _format_inline_code(
                f"{prefix}aiuser triggers allowlist", max_length=60
            )
            allowlist_lines.append(f"Admins: {allowlist_cmd} to view all.")
    else:
        allowlist_lines.append("Trigger allowlist: Off (anyone in enabled channels)")

    removelist_regexes = config.get("removelist_regexes") or []
    regexes_num = len(removelist_regexes)
    if regexes_num:
        filters_text = f"{regexes_num} {'pattern' if regexes_num == 1 else 'patterns'}"
    else:
        filters_text = "None"
    ignore_regex = config.get("ignore_regex")
    ignore_text = (
        _format_inline_code(ignore_regex, max_length=_MAX_IGNORE_REGEX_LENGTH)
        if ignore_regex
        else "None"
    )

    access_lines = [
        f"Member opt-in: {optin_label}",
        f"Public forget: {forget_state}",
        *allowlist_lines,
        f"Response filters: {filters_text}",
        f"Ignore regex: {ignore_text}",
    ]
    embed.add_field(
        name="Access & filters",
        value="\n".join(access_lines),
        inline=False,
    )

    parameters_value = _format_parameters_field(config.get("parameters"), prefix)
    if parameters_value is not None:
        embed.add_field(
            name="Custom parameters",
            value=parameters_value,
            inline=False,
        )

    embed.set_footer(
        text=_clamp_text(
            f"aiuser v{version} · Run {prefix}help aiuser for commands",
            _DISCORD_FOOTER_LIMIT,
        )
    )
    return _enforce_embed_limits(embed)
