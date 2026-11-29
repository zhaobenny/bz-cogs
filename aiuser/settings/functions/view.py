from __future__ import annotations

import logging
from collections.abc import Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING

import discord

from aiuser.config.defaults import DEFAULT_TOOL_CALL_ROUNDS
from aiuser.config.model_info import get_model_info
from aiuser.functions import names
from aiuser.functions.scrape.providers import (
    FIRECRAWL as SCRAPE_FIRECRAWL,
)
from aiuser.functions.scrape.providers import (
    NATIVE as SCRAPE_NATIVE,
)
from aiuser.functions.search.providers import (
    NATIVE as SEARCH_NATIVE,
)
from aiuser.functions.search.providers import (
    PROVIDER_KEY_SERVICES as SEARCH_KEY_SERVICES,
)
from aiuser.functions.search.providers import (
    SEARXNG as SEARCH_SEARXNG,
)
from aiuser.providers.llm.codex.chatgpt import CODEX_ENDPOINT_MODE
from aiuser.providers.llm.openai_compatible.endpoints import (
    CompatEndpointKind,
    get_openai_compat_kind,
    is_openrouter_endpoint,
)
from aiuser.providers.speech.tts import DEFAULT_MODELS, DEFAULT_VOICES
from aiuser.settings.functions.utilities import (
    modal_credentials_error,
    mutate_guild_mcp_server,
    mutate_guild_tools,
    provider_key_error,
    set_guild_function_calling,
    set_guild_tool_call_rounds,
)
from aiuser.utils.utilities import truncate_text

if TYPE_CHECKING:
    from redbot.core import commands

logger = logging.getLogger("red.bz_cogs.aiuser.settings.tools")

MCP_PAGE_SIZE = 25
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
class ToolToggleEntry:
    key: str
    label: str
    tool_names: tuple[str, ...]
    description: str


TOOL_TOGGLE_ENTRIES: tuple[ToolToggleEntry, ...] = (
    ToolToggleEntry("search", "Search", (names.SEARCH_WEB,), "Search the web"),
    ToolToggleEntry("scrape", "Scrape", (names.OPEN_URL,), "Read web pages"),
    ToolToggleEntry("image", "Image", (names.IMAGE_REQUEST,), "Generate images"),
    ToolToggleEntry("voice", "Voice", (names.VOICE_REQUEST,), "Generate voice audio"),
    ToolToggleEntry(
        "weather_forecast",
        "Weather: forecasts",
        (names.GET_WEATHER,),
        "Check weather forecasts",
    ),
    ToolToggleEntry(
        "weather_daytime",
        "Weather: daytime",
        (names.IS_DAYTIME,),
        "Check if it is daytime",
    ),
    ToolToggleEntry(
        "wolfram_alpha",
        "Wolfram Alpha",
        (names.ASK_WOLFRAM_ALPHA,),
        "Query Wolfram Alpha",
    ),
    ToolToggleEntry(
        "code_runner",
        "Code Runner",
        (names.RUN_PYTHON_CODE,),
        "Run Python code via Modal",
    ),
    ToolToggleEntry(
        "memory",
        "Memory",
        (names.READ_MEMORY, names.SAVE_MEMORY),
        "Read and save server memories",
    ),
    ToolToggleEntry(
        "discord_reactions",
        "Discord: reactions",
        (names.ADD_REACTION,),
        "Add reactions to messages",
    ),
    ToolToggleEntry(
        "discord_info",
        "Discord: info",
        (names.GET_DISCORD_INFO,),
        "Look up Discord server info",
    ),
    ToolToggleEntry(
        "no_response",
        "No Response",
        (names.DO_NOT_RESPOND,),
        "Let the bot choose not to reply",
    ),
)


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
    prereq_hints: tuple[tuple[str, str], ...] = ()


async def _load_prereq_hints(
    cog,
    *,
    search_provider: str,
    search_endpoint: str | None,
    scrape_provider: str,
    voice_provider: str,
    enabled_set: set[str],
) -> tuple[tuple[str, str], ...]:
    """Check prerequisites for unpicked tools so the picker can flag missing setup."""
    hints: list[tuple[str, str]] = []
    custom_endpoint: str | None = None
    endpoint_loaded = False

    async def get_custom_endpoint() -> str | None:
        nonlocal custom_endpoint, endpoint_loaded
        if not endpoint_loaded:
            custom_endpoint = await cog.config.custom_openai_endpoint()
            endpoint_loaded = True
        return custom_endpoint

    if names.SEARCH_WEB not in enabled_set:
        provider = search_provider.lower()
        if provider == SEARCH_NATIVE:
            endpoint = await get_custom_endpoint()
            if endpoint == CODEX_ENDPOINT_MODE or get_openai_compat_kind(
                endpoint
            ) not in {
                CompatEndpointKind.OPENAI,
                CompatEndpointKind.OPENROUTER,
            }:
                hints.append(("search", "needs OpenAI or OpenRouter"))
        elif key_service := SEARCH_KEY_SERVICES.get(provider):
            tokens = await cog.bot.get_shared_api_tokens(key_service)
            if not tokens.get("api_key"):
                hints.append(
                    ("search", f"needs {_format_provider_name(key_service)} API key")
                )
        elif provider == SEARCH_SEARXNG and not search_endpoint:
            hints.append(("search", "needs SearXNG endpoint"))

    if names.OPEN_URL not in enabled_set:
        provider = scrape_provider.lower()
        if provider == SCRAPE_NATIVE:
            if not is_openrouter_endpoint(await get_custom_endpoint()):
                hints.append(("scrape", "needs OpenRouter"))
        elif provider == SCRAPE_FIRECRAWL:
            tokens = await cog.bot.get_shared_api_tokens(provider)
            if not tokens.get("api_key"):
                hints.append(
                    ("scrape", f"needs {_format_provider_name(provider)} API key")
                )

    if names.VOICE_REQUEST not in enabled_set:
        provider = voice_provider.lower()
        tokens = await cog.bot.get_shared_api_tokens(provider)
        if not tokens.get("api_key"):
            hints.append(("voice", f"needs {_format_provider_name(provider)} API key"))

    if names.ASK_WOLFRAM_ALPHA not in enabled_set:
        tokens = await cog.bot.get_shared_api_tokens("wolfram_alpha")
        if not tokens.get("app_id"):
            hints.append(("wolfram_alpha", "needs Wolfram Alpha app_id"))

    if names.RUN_PYTHON_CODE not in enabled_set:
        tokens = await cog.bot.get_shared_api_tokens("modal")
        if not (tokens.get("token_id") and tokens.get("token_secret")):
            hints.append(("code_runner", "needs Modal tokens"))

    return tuple(hints)


async def load_tool_settings_snapshot(
    cog, guild: discord.Guild
) -> ToolSettingsSnapshot:
    guild_conf = cog.config.guild(guild)
    enabled = bool(await guild_conf.function_calling())
    enabled_tools = tuple(await guild_conf.function_calling_functions() or [])
    enabled_set = set(enabled_tools)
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

    prereq_hints = await _load_prereq_hints(
        cog,
        search_provider=search_provider,
        search_endpoint=search_endpoint,
        scrape_provider=scrape_provider,
        voice_provider=voice_provider,
        enabled_set=enabled_set,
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
        prereq_hints=prereq_hints,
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


def _mcp_page_count(server_count: int) -> int:
    if server_count <= 0:
        return 0
    return (server_count + MCP_PAGE_SIZE - 1) // MCP_PAGE_SIZE


def build_tool_settings_embed(
    snapshot: ToolSettingsSnapshot,
    color: discord.Color,
    prefix: str,
    *,
    mcp_page: int = 0,
    expired: bool = False,
) -> discord.Embed:
    enabled_set = set(snapshot.enabled_tools)
    selected_entry_count = sum(
        1
        for entry in TOOL_TOGGLE_ENTRIES
        if any(tool_name in enabled_set for tool_name in entry.tool_names)
    )

    status_label = "**Enabled**" if snapshot.enabled else "**Paused**"
    header_parts = [
        status_label,
        f"**{selected_entry_count}/{len(TOOL_TOGGLE_ENTRIES)}** tools",
    ]
    if snapshot.all_mcp_servers:
        header_parts.append(
            f"**{len(snapshot.enabled_mcp_servers)}/{len(snapshot.all_mcp_servers)}** MCP"
        )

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

        list_cmd = _format_inline_code(f"{prefix}aiuser tools mcp list", max_length=60)
        total_pages = _mcp_page_count(len(snapshot.all_mcp_servers))
        if total_pages > 1:
            clamped_page = max(0, min(mcp_page, total_pages - 1))
            start = clamped_page * MCP_PAGE_SIZE + 1
            end = min(start + MCP_PAGE_SIZE - 1, len(snapshot.all_mcp_servers))
            mcp_lines.append(
                f"Picker page {clamped_page + 1}/{total_pages} "
                f"({start}-{end} of {len(snapshot.all_mcp_servers)}) · {list_cmd}"
            )
        elif omitted_any:
            mcp_lines.append(f"Run {list_cmd} to view all.")

        embed.add_field(
            name="MCP servers",
            value="\n".join(mcp_lines),
            inline=False,
        )

    if expired:
        footer_text = f"Menu expired. Run {prefix}aiuser tools status again."
    else:
        footer_text = (
            f"Run {prefix}aiuser tools <tool> for provider and advanced settings"
        )
    embed.set_footer(text=footer_text)
    return _enforce_embed_limits(embed)


async def _validate_tool_enable(
    cog, ctx: commands.Context, entry: ToolToggleEntry
) -> str | None:
    guild_conf = cog.config.guild(ctx.guild)
    if entry.key == "search":
        provider = (
            (await guild_conf.function_calling_search_provider() or "exa")
            .strip()
            .lower()
        )
        if provider == SEARCH_NATIVE:
            endpoint = await cog.config.custom_openai_endpoint()
            if endpoint == CODEX_ENDPOINT_MODE or get_openai_compat_kind(
                endpoint
            ) not in {
                CompatEndpointKind.OPENAI,
                CompatEndpointKind.OPENROUTER,
            }:
                return (
                    "Search: Native search requires an OpenAI or OpenRouter endpoint."
                )
        key_service = SEARCH_KEY_SERVICES.get(provider)
        if key_service:
            key_error = await provider_key_error(cog.bot, ctx, key_service)
            if key_error:
                return f"Search: {key_error}"
        if (
            provider == SEARCH_SEARXNG
            and not await guild_conf.function_calling_search_endpoint()
        ):
            return (
                "Search: SearXNG endpoint not set! Set it using "
                f"`{ctx.clean_prefix}aiuser tools search endpoint set <url>`."
            )
        return None

    if entry.key == "scrape":
        provider = (
            (await guild_conf.function_calling_scrape_provider() or "local")
            .strip()
            .lower()
        )
        if provider == SCRAPE_NATIVE and not is_openrouter_endpoint(
            await cog.config.custom_openai_endpoint()
        ):
            return "Scrape: Native web fetch requires an OpenRouter endpoint."
        if provider == SCRAPE_FIRECRAWL:
            key_error = await provider_key_error(cog.bot, ctx, provider)
            if key_error:
                return f"Scrape: {key_error}"
        return None

    if entry.key == "voice":
        provider = (
            (await guild_conf.function_calling_voice_provider() or "openai")
            .strip()
            .lower()
        )
        key_error = await provider_key_error(cog.bot, ctx, provider)
        if key_error:
            return f"Voice: {key_error}"
        return None

    if entry.key == "wolfram_alpha":
        key_error = await provider_key_error(
            cog.bot, ctx, "wolfram_alpha", key_name="app_id"
        )
        if key_error:
            return f"Wolfram Alpha: {key_error}"
        return None

    if entry.key == "code_runner":
        key_error = await modal_credentials_error(cog.bot, ctx)
        if key_error:
            return f"Code Runner: {key_error}"
        return None

    return None


def _entry_summary(entry: ToolToggleEntry, snapshot: ToolSettingsSnapshot) -> str:
    if entry.key == "search":
        return f"Web search ({_format_provider_name(snapshot.search_provider)})"
    if entry.key == "scrape":
        return f"Read web pages ({_format_provider_name(snapshot.scrape_provider)})"
    if entry.key == "image":
        model = snapshot.image_model or "Default"
        return f"Generate images ({model})"
    if entry.key == "voice":
        return f"Generate voice ({_format_provider_name(snapshot.voice_provider)})"
    return entry.description


def _tool_option_display(
    entry: ToolToggleEntry,
    snapshot: ToolSettingsSnapshot,
    enabled_set: set[str],
    prereq_map: dict[str, str],
) -> tuple[str, str, bool]:
    """Return ``(emoji, description, target_enable)`` for a built-in select option."""
    present = [tool for tool in entry.tool_names if tool in enabled_set]
    summary = _entry_summary(entry, snapshot)

    if len(present) == len(entry.tool_names):
        if snapshot.enabled:
            return "🟢", truncate_text(f"On · {summary}", 100), False
        return "⏸️", truncate_text(f"Paused · {summary}", 100), False

    if present:
        if entry.key == "memory":
            active_half = "read" if names.READ_MEMORY in present else "save"
            if snapshot.enabled:
                desc = f"Partial ({active_half} only) · select to enable both"
            else:
                desc = f"Partial ({active_half} only, paused) · select to select both"
        else:
            desc = (
                "Partial · select to enable all"
                if snapshot.enabled
                else "Partial (paused) · select to select all"
            )
        return "🟡", truncate_text(desc, 100), True

    if hint := prereq_map.get(entry.key):
        return "⚪", truncate_text(f"Off · {hint}", 100), True
    return "⚪", truncate_text(f"Off · {summary}", 100), True


class MaxRoundsModal(discord.ui.Modal, title="Set max tool-call rounds"):
    def __init__(self, view: ToolSettingsView, current_rounds: int):
        super().__init__(timeout=300)
        self.tool_view = view
        self.rounds_input = discord.ui.TextInput(
            label="Rounds per response",
            default=str(current_rounds),
            placeholder="Tool-call rounds before the bot must reply",
            max_length=4,
        )
        self.add_item(self.rounds_input)

    async def on_submit(self, interaction: discord.Interaction):
        if not await self.tool_view.interaction_check(interaction):
            return
        if self.tool_view.is_finished():
            return await interaction.response.send_message(
                f"This menu has timed out. Run `{self.tool_view.ctx.clean_prefix}aiuser tools status` again.",
                ephemeral=True,
            )
        raw_value = str(self.rounds_input).strip()
        try:
            rounds = int(raw_value)
        except ValueError:
            return await interaction.response.send_message(
                "Please enter a positive whole number.", ephemeral=True
            )
        if rounds < 1:
            return await interaction.response.send_message(
                "Please enter a positive whole number.", ephemeral=True
            )

        await interaction.response.defer()
        await set_guild_tool_call_rounds(
            self.tool_view.cog.config, self.tool_view.ctx.guild, rounds
        )
        embed = await self.tool_view.refresh()
        await self.tool_view.update_interaction_message(interaction, embed)

    async def on_error(self, interaction: discord.Interaction, error: Exception):
        logger.exception("Max tool-call rounds modal failed", exc_info=error)
        message = "Couldn't update max rounds. Check Red's logs and try again."
        if interaction.response.is_done():
            await interaction.followup.send(message, ephemeral=True)
        else:
            await interaction.response.send_message(message, ephemeral=True)


class ToolSettingsView(discord.ui.View):
    def __init__(
        self,
        cog,
        ctx: commands.Context,
        color: discord.Color,
        snapshot: ToolSettingsSnapshot,
    ):
        super().__init__(timeout=300)
        self.cog = cog
        self.ctx = ctx
        self.color = color
        self.snapshot = snapshot
        self.message: discord.Message | None = None
        self.mcp_page: int = 0
        self._master_target_enabled: bool = not snapshot.enabled
        self._tool_target_state: dict[str, bool] = {}
        self._mcp_target_state: dict[str, bool] = {}
        self._rebuild_items()

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id == self.ctx.author.id and await self.cog.bot.is_owner(
            interaction.user
        ):
            return True
        await interaction.response.send_message(
            "Only the bot owner who opened this menu can change tool settings.",
            ephemeral=True,
        )
        return False

    async def on_timeout(self):
        for item in self.children:
            item.disabled = True
        if self.message:
            try:
                await self.message.edit(
                    embed=self.build_embed(expired=True),
                    view=self,
                )
            except discord.HTTPException:
                pass

    async def on_error(
        self,
        interaction: discord.Interaction,
        error: Exception,
        item: discord.ui.Item,
    ):
        logger.exception("Tool settings interaction failed", exc_info=error)
        message = "Couldn't update tool settings. Check Red's logs and try again."
        if interaction.response.is_done():
            await interaction.followup.send(message, ephemeral=True)
        else:
            await interaction.response.send_message(message, ephemeral=True)

    def build_embed(self, *, expired: bool = False) -> discord.Embed:
        return build_tool_settings_embed(
            self.snapshot,
            self.color,
            self.ctx.clean_prefix,
            mcp_page=self.mcp_page,
            expired=expired,
        )

    async def refresh(self) -> discord.Embed:
        self.snapshot = await load_tool_settings_snapshot(self.cog, self.ctx.guild)
        self._rebuild_items()
        return self.build_embed()

    async def update_interaction_message(
        self, interaction: discord.Interaction, embed: discord.Embed
    ) -> None:
        try:
            await interaction.edit_original_response(embed=embed, view=self)
        except discord.HTTPException:
            if self.message:
                try:
                    await self.message.edit(embed=embed, view=self)
                except discord.HTTPException:
                    pass

    def _rebuild_items(self) -> None:
        self.clear_items()
        enabled_set = set(self.snapshot.enabled_tools)
        prereq_map = dict(self.snapshot.prereq_hints)
        self._master_target_enabled = not self.snapshot.enabled
        self._tool_target_state = {}
        self._mcp_target_state = {}

        tool_options: list[discord.SelectOption] = []
        for entry in TOOL_TOGGLE_ENTRIES:
            emoji, description, target_enable = _tool_option_display(
                entry, self.snapshot, enabled_set, prereq_map
            )
            self._tool_target_state[entry.key] = target_enable
            tool_options.append(
                discord.SelectOption(
                    label=entry.label,
                    value=entry.key,
                    emoji=emoji,
                    description=description,
                )
            )

        tool_select = discord.ui.Select(
            placeholder="Toggle a built-in tool...",
            min_values=1,
            max_values=1,
            options=tool_options,
            row=0,
        )
        tool_select.callback = self._on_tools_select
        self.add_item(tool_select)

        next_row = 1
        total_mcp_pages = _mcp_page_count(len(self.snapshot.all_mcp_servers))
        if total_mcp_pages > 0:
            self.mcp_page = max(0, min(self.mcp_page, total_mcp_pages - 1))
            start = self.mcp_page * MCP_PAGE_SIZE
            page_servers = self.snapshot.all_mcp_servers[start : start + MCP_PAGE_SIZE]
            enabled_mcp_set = set(self.snapshot.enabled_mcp_servers)

            mcp_options: list[discord.SelectOption] = []
            for name in page_servers:
                is_selected = name in enabled_mcp_set
                self._mcp_target_state[name] = not is_selected
                if is_selected:
                    emoji = "🟢" if self.snapshot.enabled else "⏸️"
                    desc = "On" if self.snapshot.enabled else "Paused"
                else:
                    emoji = "⚪"
                    desc = "Off"
                mcp_options.append(
                    discord.SelectOption(
                        label=name[:100],
                        value=name,
                        emoji=emoji,
                        description=desc,
                    )
                )

            placeholder = (
                f"Toggle an MCP server (page {self.mcp_page + 1}/{total_mcp_pages})..."
                if total_mcp_pages > 1
                else "Toggle an MCP server..."
            )
            mcp_select = discord.ui.Select(
                placeholder=placeholder,
                min_values=1,
                max_values=1,
                options=mcp_options,
                row=next_row,
            )
            mcp_select.callback = self._on_mcp_select
            self.add_item(mcp_select)
            next_row += 1

            if total_mcp_pages > 1:
                prev_button = discord.ui.Button(
                    label="Previous MCP page",
                    style=discord.ButtonStyle.secondary,
                    disabled=self.mcp_page == 0,
                    row=next_row,
                )
                prev_button.callback = self._on_mcp_prev
                self.add_item(prev_button)

                next_button = discord.ui.Button(
                    label="Next MCP page",
                    style=discord.ButtonStyle.secondary,
                    disabled=self.mcp_page >= total_mcp_pages - 1,
                    row=next_row,
                )
                next_button.callback = self._on_mcp_next
                self.add_item(next_button)
                next_row += 1
        else:
            self.mcp_page = 0

        toggle_button = discord.ui.Button(
            label="Pause tool use" if self.snapshot.enabled else "Resume tool use",
            style=(
                discord.ButtonStyle.danger
                if self.snapshot.enabled
                else discord.ButtonStyle.success
            ),
            row=next_row,
        )
        toggle_button.callback = self._on_toggle_master
        self.add_item(toggle_button)

        rounds_button = discord.ui.Button(
            label=f"Max rounds: {self.snapshot.tool_call_rounds}",
            style=discord.ButtonStyle.secondary,
            row=next_row,
        )
        rounds_button.callback = self._on_max_rounds
        self.add_item(rounds_button)

    async def _on_tools_select(self, interaction: discord.Interaction):
        values = interaction.data.get("values", [])
        if not values:
            return await interaction.response.defer()
        entry = next(
            (item for item in TOOL_TOGGLE_ENTRIES if item.key == values[0]),
            None,
        )
        if entry is None:
            return await interaction.response.defer()

        target_enabled = self._tool_target_state.get(entry.key)
        await interaction.response.defer()

        if target_enabled is None:
            embed = await self.refresh()
            return await self.update_interaction_message(interaction, embed)

        feedback: str | None = None
        if target_enabled:
            current_tools = set(
                await self.cog.config.guild(self.ctx.guild).function_calling_functions()
                or []
            )
            if all(tool in current_tools for tool in entry.tool_names):
                feedback = f"{entry.label} was already on. Refreshed this view."
            else:
                error = await _validate_tool_enable(self.cog, self.ctx, entry)
                if error:
                    feedback = error
                else:
                    changed, _ = await mutate_guild_tools(
                        self.cog.config,
                        self.ctx.guild,
                        entry.tool_names,
                        True,
                        enable_master=False,
                    )
                    if not changed:
                        feedback = f"{entry.label} was already on. Refreshed this view."
                    elif (
                        entry.key == "memory"
                        and not await self.cog.config.guild(
                            self.ctx.guild
                        ).query_memories()
                    ):
                        feedback = (
                            "Saved memory retrieval is still off. Enable it with "
                            f"`{self.ctx.clean_prefix}aiuser memory enable`."
                        )
        else:
            changed, _ = await mutate_guild_tools(
                self.cog.config,
                self.ctx.guild,
                entry.tool_names,
                False,
                enable_master=False,
            )
            if not changed:
                feedback = f"{entry.label} was already off. Refreshed this view."

        embed = await self.refresh()
        await self.update_interaction_message(interaction, embed)

        if feedback:
            await interaction.followup.send(
                truncate_text(feedback, 1900), ephemeral=True
            )

    async def _on_mcp_select(self, interaction: discord.Interaction):
        values = interaction.data.get("values", [])
        if not values:
            return await interaction.response.defer()
        name = values[0]
        target_enabled = self._mcp_target_state.get(name)
        await interaction.response.defer()

        if target_enabled is None:
            embed = await self.refresh()
            return await self.update_interaction_message(interaction, embed)

        changed, error = await mutate_guild_mcp_server(
            self.cog.config,
            self.ctx.guild,
            name,
            target_enabled,
            enable_master=False,
            services=self.cog.services,
        )

        embed = await self.refresh()
        await self.update_interaction_message(interaction, embed)

        if error:
            await interaction.followup.send(truncate_text(error, 1900), ephemeral=True)
        elif not changed:
            state_word = "on" if target_enabled else "off"
            await interaction.followup.send(
                f"MCP server {_format_inline_code(name, max_length=60)} was already {state_word}. Refreshed this view.",
                ephemeral=True,
            )

    async def _on_toggle_master(self, interaction: discord.Interaction):
        target_enabled = self._master_target_enabled
        await interaction.response.defer()
        changed = await set_guild_function_calling(
            self.cog.config, self.ctx.guild, target_enabled
        )
        embed = await self.refresh()
        await self.update_interaction_message(interaction, embed)

        if not changed:
            state_word = "enabled" if target_enabled else "paused"
            await interaction.followup.send(
                f"Tool use was already {state_word}. Refreshed this view.",
                ephemeral=True,
            )

    async def _on_max_rounds(self, interaction: discord.Interaction):
        await interaction.response.send_modal(
            MaxRoundsModal(self, self.snapshot.tool_call_rounds)
        )

    async def _on_mcp_prev(self, interaction: discord.Interaction):
        await interaction.response.defer()
        self.mcp_page = max(0, self.mcp_page - 1)
        embed = await self.refresh()
        await self.update_interaction_message(interaction, embed)

    async def _on_mcp_next(self, interaction: discord.Interaction):
        await interaction.response.defer()
        self.mcp_page += 1
        embed = await self.refresh()
        await self.update_interaction_message(interaction, embed)
