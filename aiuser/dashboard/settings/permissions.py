"""Map dashboard operations to Red commands. Never invoke a command to check it."""

from __future__ import annotations

import logging
from types import SimpleNamespace

import discord
from discord.ext.commands.view import StringView
from redbot.core import commands
from redbot.core.commands.requires import PermState

from aiuser.config.defaults import DEFAULT_REMOVE_PATTERNS
from aiuser.dashboard.settings.schema import (
    CHANNEL,
    GUILD,
    MEMBER,
    OWNER,
    ROLE,
    load_object,
)

log = logging.getLogger("red.bz_cogs.aiuser")
# Command paths relative to aiuser. The first is the read operation.
RULES = {
    "custom_text_prompt": ("prompt show server", "prompt set", "prompt clear"),
    "presets": ("prompt preset", "prompt preset add", "prompt preset remove"),
    "messages_min_length": (
        "reply minimum_length",
        "reply minimum_length set",
        "reply minimum_length clear",
    ),
    "ignore_regex": ("reply ignore", "reply ignore set", "reply ignore clear"),
    "removelist_regexes": (
        "response filters",
        "response filters add",
        "response filters remove",
        "response filters reset",
    ),
    "channels_whitelist": ("channels list", "channels remove"),
    "roles_whitelist": (
        "triggers allowlist",
        "triggers allowlist add",
        "triggers allowlist remove",
        "triggers allowlist clear",
    ),
    "reply_to_webhooks": (
        "triggers webhook show",
        "triggers webhook enable",
        "triggers webhook disable",
        "triggers webhook clear",
    ),
    "webhook_whitelist_enabled": (
        "triggers webhook allowlist status",
        "triggers webhook allowlist enable",
        "triggers webhook allowlist disable",
    ),
    "webhook_user_whitelist": (
        "triggers webhook allowlist",
        "triggers webhook allowlist add",
        "triggers webhook allowlist remove",
        "triggers webhook allowlist clear",
    ),
    "public_forget": (
        "triggers public_forget",
        "triggers public_forget enable",
        "triggers public_forget disable",
    ),
    "query_memories": ("memory status", "memory enable", "memory disable"),
    "random_messages_prompts": (
        "random prompts",
        "random prompts add",
        "random prompts remove",
        "random prompts clear",
    ),
    "weights": ("response weights", "response weights add", "response weights remove"),
    "optin_by_default": (
        "consent default",
        "consent default enable",
        "consent default disable",
    ),
    "optin_disable_embed": (
        "consent warning",
        "consent warning enable",
        "consent warning disable",
    ),
}
RULES["members_whitelist"] = RULES["roles_whitelist"]
PROMPT_READ = {
    CHANNEL: "prompt show channels",
    ROLE: "prompt show roles",
    MEMBER: "prompt show members",
}


async def command_access(cog, member: discord.Member) -> frozenset[str]:
    """Evaluate Red's actual parent/cog chain for this request.

    There is no originating channel. Don't borrow a channel-specific allow or
    bypass a channel-specific deny. Those commands stay in Discord. For the
    remaining rules only guild permissions matter to our commands. Use a real
    mutually writable text channel where the bot can respond for Red's checks.
    """
    guild = member.guild

    def eligible(channel):
        user = channel.permissions_for(member)
        bot = channel.permissions_for(guild.me)
        return (
            user.view_channel
            and user.send_messages
            and bot.view_channel
            and bot.send_messages
            and bot.embed_links
            and bot.add_reactions
        )

    channels = [c for c in guild.text_channels if eligible(c)]
    if not channels or not await cog.bot.allowed_by_whitelist_blacklist(member):
        return frozenset()
    prefix = (await cog.bot.get_valid_prefixes(guild))[0]
    paths = {path for group in RULES.values() for path in group}
    paths.update((*PROMPT_READ.values(), "prompt reset_all"))
    paths.update(("memory list", "memory show", "memory add", "memory remove"))
    allowed = set()
    blocked = {}

    def unavailable(cmd):
        if cmd not in blocked:
            blocked[cmd] = any(
                cmd.requires.get_rule(c.id, guild.id)
                in (
                    PermState.ACTIVE_ALLOW,
                    PermState.ACTIVE_DENY,
                    PermState.CAUTIOUS_ALLOW,
                )
                for c in guild.channels
            )
        return blocked[cmd]

    for path in paths:
        command = cog.bot.get_command(f"aiuser {path}")
        if not command or command.cog is not cog:
            continue
        chain = [command, *command.parents]
        if unavailable(cog) or any(
            not c.is_enabled(guild) or unavailable(c) for c in chain
        ):
            continue
        # Passive grants on ancestors also take precedence over role rules.
        # Never use a context in which one could mask a role denial.
        for channel in channels:
            sources = (
                channel,
                channel.category,
                member.voice.channel if member.voice else None,
            )
            if any(
                obj.requires.get_rule(source.id, guild.id) is PermState.PASSIVE_ALLOW
                for source in sources
                if source
                for obj in (cog, *chain)
            ):
                continue
            content = prefix + command.qualified_name
            message = SimpleNamespace(
                author=member,
                permissions=channel.permissions_for(member),
                channel=channel,
                guild=guild,
                content=content,
                _state=member._state,
                attachments=[],
                created_at=discord.utils.utcnow(),
            )
            ctx = commands.Context(
                bot=cog.bot,
                message=message,
                view=StringView(content),
                prefix=prefix,
                command=command,
                invoked_with=command.name,
            )
            try:
                if not await cog.bot.can_run(ctx, call_once=True):
                    continue
                if await command.can_run(
                    ctx, check_all_parents=True, change_permission_state=False
                ):
                    allowed.add(path)
                break
            except commands.CommandError:
                break
            except Exception:
                log.exception("Unable to verify dashboard permissions for %s", path)
                return frozenset()
    return frozenset(allowed)


def visible(field, access, scope=GUILD):
    if field.access in access:
        return True
    rules = RULES.get(field.key)
    if not rules or field.access == OWNER or rules[0] not in access:
        return False
    if field.key == "custom_text_prompt" and "prompt set" not in access:
        return False
    if (
        field.key == "custom_text_prompt"
        and scope in PROMPT_READ
        and PROMPT_READ[scope] not in access
    ):
        return False
    if field.key == "presets" and not {"prompt show server", "prompt set"} <= access:
        return False
    return any(action in access for action in rules[1:])


def can_read_memories(access):
    return OWNER in access or {"memory list", "memory show"} <= set(access)


def can_edit_memories(access):
    return can_read_memories(access) and (OWNER in access or "memory add" in access)


def write_only_prompt(access):
    return "prompt set" in access and "prompt show server" not in access


def required_actions(change):
    key = change.field.key
    _, *actions = RULES[key]
    old, new = change.old_raw, change.new_raw
    if key == "channels_whitelist":
        return {actions[0]}
    if key in ("custom_text_prompt", "messages_min_length", "ignore_regex"):
        return {actions[int(new is None)]}
    if change.field.type in ("bool", "inverted_bool"):
        if new is None:
            return {actions[2]}
        return {actions[0 if change.field.to_page(new) else 1]}
    if key in ("presets", "weights"):
        old, new = load_object(old), load_object(new)
        added = any(old.get(k) != v for k, v in new.items())
        removed = any(
            k not in new or (key == "presets" and new[k] != v) for k, v in old.items()
        )
    else:
        added, removed = set(new) - set(old), set(old) - set(new)
    needed = set()
    if added:
        needed.add(actions[0])
    if removed:
        needed.add(actions[1])
    if key in ("removelist_regexes", "random_messages_prompts"):
        if added and new[: len(old)] != old:
            needed.add(actions[1])
        if removed and [item for item in old if item not in removed] != new:
            needed.add(actions[0])
    # A reorder is still a mutation.
    return needed or set(actions[:2])


def can_change(change, access, *, empty_allowlist=False):
    field = change.field
    if field.access in access:
        return True
    if not visible(field, access, change.scope):
        return False
    if required_actions(change) <= access:
        return True
    if field.key == "removelist_regexes":
        return (
            change.new_raw == DEFAULT_REMOVE_PATTERNS
            and "response filters reset" in access
        )
    if field.key in ("webhook_user_whitelist", "random_messages_prompts"):
        return not change.new_raw and RULES[field.key][-1] in access
    return (
        field.key in ("roles_whitelist", "members_whitelist")
        and empty_allowlist
        and not change.new_raw
        and "triggers allowlist clear" in access
    )
