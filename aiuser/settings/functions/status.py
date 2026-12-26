from __future__ import annotations

import re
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
    "modal": "Modal",
    "wolfram_alpha": "Wolfram Alpha",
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


def format_provider_name(name: str) -> str:
    normalized = str(name).strip().lower()
    if normalized in _PROVIDER_DISPLAY_NAMES:
        return _PROVIDER_DISPLAY_NAMES[normalized]
    cleaned = discord.utils.escape_markdown(str(name).replace("\n", " ").strip())
    return truncate_text(cleaned, 40)


def _format_inline_code(value: str, max_length: int | None = None) -> str:
    text = str(value).replace("\n", " ")

    def wrap(raw: str) -> str:
        if "`" in raw:
            escaped = re.sub(r"(?<=`)(?=`)", "\u200b", raw)
            pad = " " if escaped.startswith("`") or escaped.endswith("`") else ""
            return f"``{pad}{escaped}{pad}``"
        return f"`{raw}`"

    rendered = wrap(text)
    if max_length is None or len(rendered) <= max_length:
        return rendered

    # Escaping can expand the text. Only truncate the content, never the delimiters.
    for budget in range(max_length - 5, 0, -1):
        candidate = text[:budget].rstrip() + "..."
        rendered = wrap(candidate)
        if len(rendered) <= max_length:
            return rendered
    return "." * min(3, max_length)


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
        if overflow > 0 and embed.description:
            reducible = max(0, len(embed.description) - 32)
            if reducible:
                cut = min(overflow, reducible)
                embed.description = truncate_text(
                    embed.description, len(embed.description) - cut
                )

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
    if not snapshot.enabled:
        command = _format_inline_code(f"{prefix}aiuser tools enable", max_length=60)
        return discord.Embed(
            title="Tool settings",
            description=f"**Disabled** · Run {command} to enable tool calling.",
            color=color,
        )

    header_parts = [
        "**Enabled**",
        f"**{selected_unit_count}/{len(TOOL_UNITS)}** tools",
    ]
    if snapshot.enabled_mcp_servers:
        header_parts.append(
            f"**{len(snapshot.enabled_mcp_servers)}/{len(snapshot.all_mcp_servers)}** MCP"
        )
    header_parts.append(f"Max rounds: `{snapshot.tool_call_rounds}`")

    header_lines = [" · ".join(header_parts)]
    if not snapshot.model_supports_tools and snapshot.current_model:
        model_code = _format_inline_code(snapshot.current_model, max_length=120)
        header_lines.append(f"⚠️ {model_code} may not support tool calling.")

    active_lines: list[str] = []

    if names.SEARCH_WEB in enabled_set:
        provider_key = snapshot.search_provider.lower()
        provider_label = format_provider_name(snapshot.search_provider)
        if provider_key == SEARCH_NATIVE:
            search_detail = provider_label
        else:
            search_parts = [provider_label]
            if provider_key == SEARCH_SEARXNG and not snapshot.search_endpoint:
                search_parts.append("endpoint not set")
            count = snapshot.search_max_results
            search_parts.append(
                "max 1 result" if count == 1 else f"max {count} results"
            )
            search_detail = ", ".join(search_parts)
        active_lines.append(f"**Search** · {search_detail}")

    if names.OPEN_URL in enabled_set:
        active_lines.append(
            f"**Scrape** · {format_provider_name(snapshot.scrape_provider)}"
        )

    if names.IMAGE_REQUEST in enabled_set:
        image_model = (
            _format_inline_code(snapshot.image_model, max_length=54)
            if snapshot.image_model
            else "Default"
        )
        image_parts = [f"model {image_model}"]
        if snapshot.image_preprompt:
            image_parts.append("preprompt set")
        image_parts.append(
            "custom endpoint" if snapshot.image_endpoint else "endpoint autodetected"
        )
        active_lines.append(f"**Image** · {', '.join(image_parts)}")

    if names.VOICE_REQUEST in enabled_set:
        voice_parts = [format_provider_name(snapshot.voice_provider)]
        if snapshot.voice_model:
            voice_parts.append(
                f"model {_format_inline_code(snapshot.voice_model, max_length=54)}"
            )
        if snapshot.voice_name:
            voice_parts.append(
                f"voice {_format_inline_code(snapshot.voice_name, max_length=54)}"
            )
        active_lines.append(f"**Voice** · {', '.join(voice_parts)}")

    memory_items = (
        (names.READ_MEMORY, "read"),
        (names.SAVE_MEMORY, "save"),
    )
    memory = ", ".join(label for tool, label in memory_items if tool in enabled_set)
    if memory:
        if not snapshot.query_memories:
            memory += " *(⚠️ retrieval off)*"
        active_lines.append(f"**Memory** · {memory}")

    for tool_name, label in (
        (names.GET_WEATHER, "Weather forecasts"),
        (names.IS_DAYTIME, "Daytime"),
    ):
        if tool_name in enabled_set:
            active_lines.append(f"**{label}**")

    if names.ASK_WOLFRAM_ALPHA in enabled_set:
        active_lines.append("**Wolfram Alpha**")

    if names.RUN_PYTHON_CODE in enabled_set:
        active_lines.append("**Code Runner**")

    for tool_name, label in (
        (names.ADD_REACTION, "Discord reactions"),
        (names.GET_DISCORD_INFO, "Discord info"),
    ):
        if tool_name in enabled_set:
            active_lines.append(f"**{label}**")

    if names.DO_NOT_RESPOND in enabled_set:
        active_lines.append("**No Response**")

    sections = ["\n".join(header_lines)]
    if active_lines:
        sections.append("\n".join(active_lines))

    if snapshot.enabled_mcp_servers:
        aliases, omitted = _format_alias_list(snapshot.enabled_mcp_servers)
        mcp_lines = ["**MCP servers**", aliases]
        if omitted:
            list_cmd = _format_inline_code(
                f"{prefix}aiuser tools mcp list", max_length=60
            )
            mcp_lines.append(f"Run {list_cmd} to view all.")
        sections.append("\n".join(mcp_lines))

    embed = discord.Embed(
        title="Tool settings",
        description="\n\n".join(sections),
        color=color,
    )
    embed.set_footer(text=f"Run {prefix}help aiuser tools for commands")
    return _enforce_embed_limits(embed)
