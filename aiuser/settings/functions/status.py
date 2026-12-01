from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

import discord

from aiuser.config.defaults import DEFAULT_TOOL_CALL_ROUNDS
from aiuser.config.model_info import get_model_info
from aiuser.functions import names
from aiuser.functions.search.providers import (
    NATIVE as SEARCH_NATIVE,
)
from aiuser.functions.search.providers import (
    SEARXNG as SEARCH_SEARXNG,
)
from aiuser.providers.speech.tts import DEFAULT_MODELS, DEFAULT_VOICES
from aiuser.utils.utilities import truncate_text

MCP_SUMMARY_LINE_LIMIT = 400

_DISCORD_DESCRIPTION_LIMIT = 4096
_DISCORD_FIELD_VALUE_LIMIT = 1024
_DISCORD_FOOTER_LIMIT = 2048
_DISCORD_EMBED_TOTAL_LIMIT = 6000

_PROVIDER_DISPLAY_NAMES = {
    "exa": "Exa",
    "searxng": "SearXNG",
    "native": "Native",
    "local": "Local",
    "firecrawl": "Firecrawl",
    "openai": "OpenAI",
    "openrouter": "OpenRouter",
    "elevenlab": "ElevenLabs",
    "finevoice": "FineVoice",
}

# Canonical 12 tool toggle units (shared semantics with `aiuser config`).
TOOL_UNITS: tuple[tuple[str, ...], ...] = (
    (names.SEARCH_WEB,),
    (names.OPEN_URL,),
    (names.IMAGE_REQUEST,),
    (names.VOICE_REQUEST,),
    (names.GET_WEATHER,),
    (names.IS_DAYTIME,),
    (names.ASK_WOLFRAM_ALPHA,),
    (names.RUN_PYTHON_CODE,),
    (names.READ_MEMORY, names.SAVE_MEMORY),
    (names.ADD_REACTION,),
    (names.GET_DISCORD_INFO,),
    (names.DO_NOT_RESPOND,),
)


def _format_provider_name(name: str) -> str:
    normalized = str(name).strip().lower()
    if normalized in _PROVIDER_DISPLAY_NAMES:
        return _PROVIDER_DISPLAY_NAMES[normalized]
    cleaned = discord.utils.escape_markdown(str(name).replace("\n", " ").strip())
    return truncate_text(cleaned, 40)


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

    budget = max(1, max_length - 6)
    while budget > 0:
        candidate = text[:budget].rstrip() + "..."
        rendered = wrap(candidate)
        if len(rendered) <= max_length:
            return rendered
        budget -= max(1, len(rendered) - max_length)
    return truncate_text(rendered, max_length)


def _enforce_embed_limits(embed: discord.Embed) -> discord.Embed:
    if embed.description and len(embed.description) > _DISCORD_DESCRIPTION_LIMIT:
        embed.description = truncate_text(embed.description, _DISCORD_DESCRIPTION_LIMIT)

    for index, field in enumerate(list(embed.fields)):
        if len(field.value) > _DISCORD_FIELD_VALUE_LIMIT:
            embed.set_field_at(
                index,
                name=field.name,
                value=truncate_text(field.value, _DISCORD_FIELD_VALUE_LIMIT),
                inline=field.inline,
            )

    if embed.footer.text and len(embed.footer.text) > _DISCORD_FOOTER_LIMIT:
        embed.set_footer(text=truncate_text(embed.footer.text, _DISCORD_FOOTER_LIMIT))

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
                value=truncate_text(field.value, len(field.value) - cut),
                inline=field.inline,
            )
            overflow -= cut

    return embed


@dataclass(frozen=True)
class ToolSettingsSnapshot:
    enabled: bool
    enabled_tools: tuple[str, ...]
    tool_call_rounds: int
    current_model: str
    model_supports_tools: bool
    query_memories: bool
    search_provider: str
    search_endpoint: str | None
    search_max_results: int
    scrape_provider: str
    image_endpoint: str | None
    image_model: str | None
    image_preprompt: str | None
    voice_provider: str
    voice_model: str | None
    voice_name: str | None
    all_mcp_servers: tuple[str, ...]
    enabled_mcp_servers: tuple[str, ...]


async def load_tool_settings_snapshot(
    cog, guild: discord.Guild
) -> ToolSettingsSnapshot:
    guild_conf = cog.config.guild(guild)
    enabled = bool(await guild_conf.function_calling())
    enabled_tools = tuple(await guild_conf.function_calling_functions() or [])
    tool_call_rounds = (
        await guild_conf.function_calling_tool_call_rounds() or DEFAULT_TOOL_CALL_ROUNDS
    )
    current_model = await guild_conf.model() or await cog.config.default_model() or ""
    model_supports_tools = get_model_info(current_model).supports_tools
    query_memories = bool(await guild_conf.query_memories())

    search_provider = (
        await guild_conf.function_calling_search_provider() or "exa"
    ).strip()
    search_endpoint = await guild_conf.function_calling_search_endpoint()
    search_max_results = await guild_conf.function_calling_search_max_results()
    scrape_provider = (
        await guild_conf.function_calling_scrape_provider() or "local"
    ).strip()

    image_endpoint = await guild_conf.function_calling_image_custom_endpoint()
    image_model = await guild_conf.function_calling_image_model()
    image_preprompt = await guild_conf.function_calling_image_preprompt()

    voice_provider = (
        await guild_conf.function_calling_voice_provider() or "openai"
    ).strip()
    voice_provider_key = voice_provider.lower()
    voice_model = await guild_conf.function_calling_voice_model() or DEFAULT_MODELS.get(
        voice_provider_key
    )
    voice_name = await guild_conf.function_calling_voice() or DEFAULT_VOICES.get(
        voice_provider_key
    )

    configured_mcp = sorted((await cog.config.mcp_servers() or {}).keys())
    configured_mcp_set = set(configured_mcp)
    enabled_mcp = sorted(
        {
            server
            for server in (await guild_conf.mcp_enabled_servers() or [])
            if server in configured_mcp_set
        }
    )

    return ToolSettingsSnapshot(
        enabled=enabled,
        enabled_tools=enabled_tools,
        tool_call_rounds=tool_call_rounds,
        current_model=current_model,
        model_supports_tools=model_supports_tools,
        query_memories=query_memories,
        search_provider=search_provider,
        search_endpoint=search_endpoint,
        search_max_results=search_max_results,
        scrape_provider=scrape_provider,
        image_endpoint=image_endpoint,
        image_model=image_model,
        image_preprompt=image_preprompt,
        voice_provider=voice_provider,
        voice_model=voice_model,
        voice_name=voice_name,
        all_mcp_servers=tuple(configured_mcp),
        enabled_mcp_servers=tuple(enabled_mcp),
    )


def _format_subtools(
    enabled_set: set[str],
    items: tuple[tuple[str, str], ...],
    extra_notes: list[str] | None = None,
) -> str:
    on_labels = [label for tool_name, label in items if tool_name in enabled_set]
    off_labels = [label for tool_name, label in items if tool_name not in enabled_set]
    notes = []
    if off_labels:
        notes.append(f"{', '.join(off_labels)} off")
    if extra_notes:
        notes.extend(extra_notes)
    summary = ", ".join(on_labels)
    if notes:
        return f"{summary} *({', '.join(notes)})*"
    return summary


def _format_alias_list(
    aliases: Sequence[str], max_chars: int = MCP_SUMMARY_LINE_LIMIT
) -> tuple[str, int]:
    """Format code-styled aliases without splitting an alias or backtick.

    Returns ``(formatted_text, omitted_count)``.
    """
    tokens = [_format_inline_code(alias) for alias in aliases]
    total = len(tokens)
    if not tokens:
        return "", 0

    full = ", ".join(tokens)
    if len(full) <= max_chars:
        return full, 0

    kept: list[str] = []
    for index, token in enumerate(tokens):
        remaining = total - (index + 1)
        candidate = ", ".join([*kept, token])
        suffix = f", and {remaining} more" if remaining > 0 else ""
        if kept and len(candidate) + len(suffix) > max_chars:
            omitted = total - len(kept)
            return f"{', '.join(kept)}, and {omitted} more", omitted
        kept.append(token)

    return ", ".join(kept), 0


def build_tool_settings_embed(
    snapshot: ToolSettingsSnapshot, color: discord.Color, prefix: str
) -> discord.Embed:
    enabled_set = set(snapshot.enabled_tools)
    selected_unit_count = sum(
        1 for unit in TOOL_UNITS if any(tool_name in enabled_set for tool_name in unit)
    )
    has_saved_selections = selected_unit_count > 0 or bool(snapshot.enabled_mcp_servers)

    if snapshot.enabled:
        status_label = "**Enabled**"
    elif has_saved_selections:
        status_label = "**Paused**"
    else:
        status_label = "**Off**"

    header_parts = [
        status_label,
        f"**{selected_unit_count}/{len(TOOL_UNITS)}** tools",
    ]
    if snapshot.all_mcp_servers:
        header_parts.append(
            f"**{len(snapshot.enabled_mcp_servers)}/{len(snapshot.all_mcp_servers)}** MCP"
        )
    header_parts.append(f"Max rounds: `{snapshot.tool_call_rounds}`")

    description_lines = [" · ".join(header_parts)]
    if (
        snapshot.enabled
        and not snapshot.model_supports_tools
        and snapshot.current_model
    ):
        model_code = _format_inline_code(snapshot.current_model, max_length=120)
        description_lines.append(f"⚠️ {model_code} may not support tool calling.")

    embed = discord.Embed(
        title="Tool settings",
        description="\n".join(description_lines),
        color=color,
    )

    active_lines: list[str] = []
    off_groups: list[str] = []

    if names.SEARCH_WEB in enabled_set:
        provider_key = snapshot.search_provider.lower()
        provider_label = _format_provider_name(snapshot.search_provider)
        if provider_key == SEARCH_NATIVE:
            search_detail = provider_label
        else:
            search_parts = [provider_label]
            if provider_key == SEARCH_SEARXNG:
                endpoint = (
                    _format_inline_code(snapshot.search_endpoint, max_length=64)
                    if snapshot.search_endpoint
                    else "endpoint not set"
                )
                search_parts.append(endpoint)
            search_parts.append(f"max {snapshot.search_max_results} results")
            search_detail = ", ".join(search_parts)
        active_lines.append(f"• **Search** · {search_detail}")
    else:
        off_groups.append("Search")

    if names.OPEN_URL in enabled_set:
        active_lines.append(
            f"• **Scrape** · {_format_provider_name(snapshot.scrape_provider)}"
        )
    else:
        off_groups.append("Scrape")

    if names.IMAGE_REQUEST in enabled_set:
        image_model = (
            _format_inline_code(snapshot.image_model, max_length=54)
            if snapshot.image_model
            else "Default"
        )
        image_endpoint = (
            _format_inline_code(snapshot.image_endpoint, max_length=54)
            if snapshot.image_endpoint
            else "Autodetected"
        )
        image_parts = [f"model {image_model}", f"endpoint {image_endpoint}"]
        if snapshot.image_preprompt:
            image_parts.append("preprompt set")
        active_lines.append(f"• **Image** · {', '.join(image_parts)}")
    else:
        off_groups.append("Image")

    if names.VOICE_REQUEST in enabled_set:
        voice_parts = [_format_provider_name(snapshot.voice_provider)]
        if snapshot.voice_model:
            voice_parts.append(
                f"model {_format_inline_code(snapshot.voice_model, max_length=54)}"
            )
        if snapshot.voice_name:
            voice_parts.append(
                f"voice {_format_inline_code(snapshot.voice_name, max_length=54)}"
            )
        active_lines.append(f"• **Voice** · {', '.join(voice_parts)}")
    else:
        off_groups.append("Voice")

    weather_items = (
        (names.GET_WEATHER, "forecasts"),
        (names.IS_DAYTIME, "daytime"),
    )
    if any(tool_name in enabled_set for tool_name, _ in weather_items):
        active_lines.append(
            f"• **Weather** · {_format_subtools(enabled_set, weather_items)}"
        )
    else:
        off_groups.append("Weather")

    if names.ASK_WOLFRAM_ALPHA in enabled_set:
        active_lines.append("• **Wolfram Alpha**")
    else:
        off_groups.append("Wolfram Alpha")

    if names.RUN_PYTHON_CODE in enabled_set:
        active_lines.append("• **Code Runner**")
    else:
        off_groups.append("Code Runner")

    memory_items = (
        (names.READ_MEMORY, "read"),
        (names.SAVE_MEMORY, "save"),
    )
    if any(tool_name in enabled_set for tool_name, _ in memory_items):
        memory_notes = [] if snapshot.query_memories else ["⚠️ retrieval off"]
        active_lines.append(
            f"• **Memory** · {_format_subtools(enabled_set, memory_items, memory_notes)}"
        )
    else:
        off_groups.append("Memory")

    discord_items = (
        (names.ADD_REACTION, "reactions"),
        (names.GET_DISCORD_INFO, "info"),
    )
    if any(tool_name in enabled_set for tool_name, _ in discord_items):
        active_lines.append(
            f"• **Discord** · {_format_subtools(enabled_set, discord_items)}"
        )
    else:
        off_groups.append("Discord")

    if names.DO_NOT_RESPOND in enabled_set:
        active_lines.append("• **No Response**")
    else:
        off_groups.append("No Response")

    active_title = "Active tools" if snapshot.enabled else "Selected tools (paused)"
    if active_lines or snapshot.enabled:
        embed.add_field(
            name=active_title,
            value=truncate_text("\n".join(active_lines), _DISCORD_FIELD_VALUE_LIMIT)
            if active_lines
            else "None",
            inline=False,
        )

    if off_groups:
        embed.add_field(
            name="Off",
            value=" · ".join(off_groups),
            inline=False,
        )

    if snapshot.all_mcp_servers:
        enabled_mcp_set = set(snapshot.enabled_mcp_servers)
        off_mcp = [
            server
            for server in snapshot.all_mcp_servers
            if server not in enabled_mcp_set
        ]
        mcp_lines: list[str] = []
        omitted_any = False

        if snapshot.enabled_mcp_servers:
            enabled_text, omitted = _format_alias_list(snapshot.enabled_mcp_servers)
            omitted_any = omitted_any or omitted > 0
            selected_label = "On" if snapshot.enabled else "Paused"
            mcp_lines.append(f"{selected_label}: {enabled_text}")

        if off_mcp:
            off_text, omitted = _format_alias_list(off_mcp)
            omitted_any = omitted_any or omitted > 0
            mcp_lines.append(f"Off: {off_text}")

        if omitted_any:
            list_cmd = _format_inline_code(
                f"{prefix}aiuser tools mcp list", max_length=60
            )
            mcp_lines.append(f"Run {list_cmd} to view all.")

        embed.add_field(
            name="MCP servers",
            value="\n".join(mcp_lines),
            inline=False,
        )

    embed.set_footer(text=f"Run {prefix}help aiuser tools for commands")
    return _enforce_embed_limits(embed)
