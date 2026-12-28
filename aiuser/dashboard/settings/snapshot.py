"""Collects the settings that the settings page shows."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import discord

from aiuser.config.defaults import (
    DEFAULT_PROMPT,
    DEFAULT_REMOVE_PATTERNS,
    DEFAULT_STT_PROVIDER,
)
from aiuser.config.model_info import get_model_info
from aiuser.config.resolver import ScopedConfigResolver
from aiuser.context.compaction.manager import COMPACTION_PROMPT
from aiuser.dashboard.settings.permissions import (
    RULES,
    can_read_memories,
    visible,
    write_only_prompt,
)
from aiuser.dashboard.settings.schema import (
    CHANNEL,
    FIELDS,
    GLOBAL,
    GUILD,
    LENGTH_LIMITS,
    MEMBER,
    OVERRIDE_SCOPES,
    OWNER,
    ROLE,
    SECTIONS,
)
from aiuser.providers.decision import DECISION_PROVIDERS, get_decision_provider_name
from aiuser.providers.speech.stt import DEFAULT_MODELS as STT_DEFAULT_MODELS
from aiuser.providers.speech.tts import DEFAULT_MODELS as TTS_DEFAULT_MODELS
from aiuser.providers.speech.tts import DEFAULT_VOICES as TTS_DEFAULT_VOICES
from aiuser.types.types import COMPATIBLE_CHANNEL_TYPES

if TYPE_CHECKING:
    from redbot.core import Config


def config_group(config: Config, guild: discord.Guild, scope: str, target_id: int):
    """Return the config group that stores *scope* settings for *target_id*."""
    if scope == GLOBAL:
        return config
    if scope == GUILD:
        return config.guild(guild)
    if scope == CHANNEL:
        return config.channel_from_id(target_id)
    if scope == ROLE:
        return config.role_from_id(target_id)
    if scope == MEMBER:
        return config.member_from_ids(guild.id, target_id)
    raise ValueError(f"unknown scope {scope}")


def member_role_ids(member: discord.Member) -> list[str]:
    return [str(role.id) for role in ScopedConfigResolver.ordered_roles(member)]


def is_visible(channel: Any, viewer: discord.Member | None) -> bool:
    """Whether the page has settings for *channel* that *viewer* can see."""
    return (
        isinstance(channel, COMPATIBLE_CHANNEL_TYPES)
        and channel.name != "___hidden___"
        and channel.permissions_for(channel.guild.me).view_channel
        and (viewer is None or channel.permissions_for(viewer).view_channel)
    )


def _visible_channels(
    guild: discord.Guild, viewer: discord.Member | None
) -> list[discord.abc.GuildChannel]:
    """Return the channels in Discord's order, without those *viewer* cannot see."""
    return [
        channel
        for _, channels in guild.by_category()
        for channel in channels
        if is_visible(channel, viewer)
    ]


async def _collect_overrides(
    config: Config,
    guild: discord.Guild,
    access: frozenset[str],
    viewer: discord.Member | None,
) -> dict[str, dict]:
    visible_ids = {channel.id for channel in _visible_channels(guild, viewer)}
    stored = {
        CHANNEL: {
            channel_id: values
            for channel_id, values in (await config.all_channels()).items()
            if channel_id in visible_ids
        },
        ROLE: {
            role_id: values
            for role_id, values in (await config.all_roles()).items()
            if guild.get_role(role_id)
        },
        MEMBER: {
            uid: row
            for uid, row in (await config.all_members(guild)).items()
            if OWNER in access or guild.get_member(uid)
        },
    }
    overrides: dict[str, dict] = {}
    for scope in OVERRIDE_SCOPES:
        fields = [
            field
            for field in FIELDS
            if scope in field.overrides and visible(field, access, scope)
        ]
        overrides[scope] = {}
        for target_id, values in stored[scope].items():
            page_values = {
                field.key: field.to_page(values[field.key], override=True)
                for field in fields
                if values.get(field.key) is not None
            }
            if page_values:
                overrides[scope][str(target_id)] = page_values
    return overrides


def channel_name(channel: discord.abc.GuildChannel) -> str:
    if isinstance(channel, (discord.VoiceChannel, discord.StageChannel)):
        return channel.name
    return f"#{channel.name}"


def _collect_names(
    guild: discord.Guild,
    members: set[str],
    viewer: discord.Member | None,
) -> dict[str, list[dict[str, Any]]]:
    """Return the names of what the page can list.

    Channels that the bot cannot see are left out, because Discord hides their names and
    the bot cannot reply there.
    """
    # Members are limited to those the settings mention, not the whole roster.
    known_members = [
        (member_id, guild.get_member(int(member_id))) for member_id in sorted(members)
    ]
    return {
        CHANNEL: [
            {"id": str(channel.id), "name": channel_name(channel)}
            for channel in _visible_channels(guild, viewer)
        ],
        ROLE: [
            {"id": str(role.id), "name": role.name} for role in reversed(guild.roles)
        ],
        MEMBER: [
            {
                "id": member_id,
                "name": member.display_name,
                "roles": member_role_ids(member),
            }
            for member_id, member in known_members
            if member
        ],
    }


def _collect_defaults(
    guild_values: dict[str, Any], global_values: dict[str, Any]
) -> dict[str, Any]:
    """Return what the bot uses for settings that are empty."""
    decision_provider = get_decision_provider_name(
        global_values["decision_provider"], global_values["custom_openai_endpoint"]
    )
    defaults = {
        "custom_text_prompt": DEFAULT_PROMPT,
        "decision_model": decision_provider
        and DECISION_PROVIDERS[decision_provider].default_model,
    }
    if not guild_values:
        return defaults
    stt = (guild_values["scan_audio_provider"] or DEFAULT_STT_PROVIDER).lower()
    tts = (guild_values["function_calling_voice_provider"] or "").strip().lower()
    model = guild_values["model"] or global_values["default_model"]
    return {
        **defaults,
        "custom_text_prompt": global_values["custom_text_prompt"] or DEFAULT_PROMPT,
        "custom_compaction_prompt": COMPACTION_PROMPT.strip(),
        "custom_model_tokens_limit": get_model_info(model).token_limit,
        "scan_audio_model": STT_DEFAULT_MODELS.get(stt),
        "function_calling_voice_model": TTS_DEFAULT_MODELS.get(tts),
        "function_calling_voice": TTS_DEFAULT_VOICES.get(tts),
    }


async def build_snapshot(
    config: Config,
    guild: discord.Guild | None,
    models: list[str],
    missing_keys: dict[str, dict[str, str]],
    access: frozenset[str],
    weight_words: dict[str, str] | None,
    viewer: discord.Member | None,
) -> dict[str, Any]:
    """Return the settings of *guild*, or the bot-wide ones without a guild.

    Only includes what *access* allows, and the channels that *viewer* can see. All bot-visible
    channels are included without a viewer.
    """
    guild_values = await config.guild(guild).all() if guild else {}
    global_values = await config.all()
    overrides = await _collect_overrides(config, guild, access, viewer) if guild else {}
    values = {
        GLOBAL: {
            field.key: field.to_page(global_values[field.key])
            for field in FIELDS
            if field.scope == GLOBAL and visible(field, access)
        },
        GUILD: {
            field.key: field.to_page(guild_values[field.key])
            for field in FIELDS
            if guild and field.scope == GUILD and visible(field, access)
        },
        **overrides,
    }
    dynamic_choices = {
        "model": models,
        "mcp": sorted(await config.mcp_servers()),
    }
    names = {}
    if guild:
        members = {*values[GUILD].get("members_whitelist", ()), *overrides[MEMBER]}
        names = _collect_names(guild, members, viewer)
    fields = [
        field
        for field in FIELDS
        if (field.scope == GLOBAL) != bool(guild) and visible(field, access)
    ]
    is_owner = OWNER in access
    descriptions = [
        field.describe(
            dynamic_choices,
            None if is_owner else global_values.get(LENGTH_LIMITS.get(field.key)),
        )
        for field in fields
    ]
    for field, description in zip(fields, descriptions):
        if not is_owner and field.key in RULES:
            description["actions"] = [
                path.split()[-1] for path in RULES[field.key][1:] if path in access
            ]
        description["overrides"] = [
            scope for scope in field.overrides if visible(field, access, scope)
        ]
    known = {field.key for field in fields}
    for description in descriptions:
        # The page cannot tell if a setting that it does not have is on
        if description["requires"] not in known:
            description["requires"] = ""
    sections = {field.section for field in fields}
    if write_only_prompt(access):
        sections.add("prompts")
    if guild and can_read_memories(access):
        sections.add("context")
    if guild and not is_owner:
        scopes = {scope for field in descriptions for scope in field["overrides"]}
        for scope, key in (
            (CHANNEL, "channels_whitelist"),
            (ROLE, "roles_whitelist"),
            (MEMBER, "members_whitelist"),
        ):
            if scope not in scopes and key not in known:
                names[scope] = []
    return {
        "access": sorted(access),
        "write_only_prompt": write_only_prompt(access),
        "prompt_limit": global_values["max_prompt_length"]
        if write_only_prompt(access)
        else None,
        "can_reset_prompts": is_owner
        or "admin" in access
        or {
            "prompt reset_all",
            "prompt clear",
            "prompt show channels",
            "prompt show roles",
            "prompt show members",
        }
        <= access,
        "guild": {"id": str(guild.id), "name": guild.name} if guild else None,
        "sections": [
            {"id": key, "title": title} for key, title in SECTIONS if key in sections
        ],
        "fields": descriptions,
        "values": values,
        "is_owner": is_owner,
        # Admins can edit the topics, but not see the switch
        "random_messages_off": "random" in sections
        and bool(guild)
        and not is_owner
        and not guild_values["random_messages_enabled"],
        "defaults": {
            key: value
            for key, value in _collect_defaults(guild_values, global_values).items()
            if key in known
            and value
            and not (
                key == "custom_text_prompt" and not is_owner and guild_values.get(key)
            )
        },
        "default_patterns": DEFAULT_REMOVE_PATTERNS,
        "weight_words": weight_words,
        "missing_keys": missing_keys,
        "names": names,
    }
