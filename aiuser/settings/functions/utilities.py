from __future__ import annotations

import asyncio
import weakref

import discord
from redbot.core import Config, checks, commands
from redbot.core.bot import Red

from aiuser.settings._groups import aiuser
from aiuser.types.abc import MixinMeta
from aiuser.utils.utilities import truncate_text

_GUILD_TOOL_SETTINGS_LOCKS: weakref.WeakValueDictionary[int, asyncio.Lock] = (
    weakref.WeakValueDictionary()
)


def guild_tool_settings_lock(guild_id: int) -> asyncio.Lock:
    """Return a shared per-guild lock serializing tool settings mutations."""
    lock = _GUILD_TOOL_SETTINGS_LOCKS.get(guild_id)
    if lock is None:
        lock = asyncio.Lock()
        _GUILD_TOOL_SETTINGS_LOCKS[guild_id] = lock
    return lock


async def provider_key_error(
    bot: Red, ctx: commands.Context, provider: str, key_name: str = "api_key"
) -> str | None:
    """Return an error string if *provider* has no *key_name* token set, else None.

    Args:
        bot: The Red bot instance.
        ctx: Redbot command invocation context (used for clean_prefix).
        provider: The shared-API-token service name (e.g. ``"exa"``).
        key_name: The token field name to check (default ``"api_key"``).
    """
    tokens = await bot.get_shared_api_tokens(provider)
    if tokens.get(key_name):
        return None
    return (
        f"{provider} {key_name} not set! Set it using "
        f"`{ctx.clean_prefix}set api {provider} {key_name},VALUE`."
    )


async def modal_credentials_error(bot: Red, ctx: commands.Context) -> str | None:
    """Return an error string if either Modal credential is missing, else None."""
    tokens = await bot.get_shared_api_tokens("modal")
    if tokens.get("token_id") and tokens.get("token_secret"):
        return None
    return (
        "[Modal.com](<https://modal.com/settings/>) API Token not set! "
        f"Set them using: \n`{ctx.clean_prefix}set api modal token_id,TOKENID` "
        f"\n`{ctx.clean_prefix}set api modal token_secret,TOKENSECRET`."
    )


async def set_guild_function_calling(
    config: Config, guild: discord.Guild, enabled: bool
) -> bool:
    """Set the guild's master tool-calling toggle under the per-guild lock.

    Returns True if the stored value changed, False if it already matched.
    """
    async with guild_tool_settings_lock(guild.id):
        guild_conf = config.guild(guild)
        current = bool(await guild_conf.function_calling())
        if current == enabled:
            return False
        await guild_conf.function_calling.set(enabled)
        return True


async def set_guild_tool_call_rounds(
    config: Config, guild: discord.Guild, rounds: int
) -> None:
    """Set the guild's max tool-call rounds under the per-guild lock."""
    async with guild_tool_settings_lock(guild.id):
        await config.guild(guild).function_calling_tool_call_rounds.set(rounds)


async def mutate_guild_tools(
    config: Config,
    guild: discord.Guild,
    tool_names: list[str] | tuple[str, ...],
    enabled: bool,
    *,
    enable_master: bool = False,
) -> tuple[bool, list[str]]:
    """Enable or disable *tool_names* for *guild* under the per-guild lock.

    Returns ``(changed, updated_tools)``.
    """
    async with guild_tool_settings_lock(guild.id):
        guild_conf = config.guild(guild)
        enabled_tools: list[str] = list(
            await guild_conf.function_calling_functions() or []
        )
        enabled_set = set(enabled_tools)

        if enabled:
            missing = [name for name in tool_names if name not in enabled_set]
            changed = bool(missing)
            if changed:
                enabled_tools.extend(missing)
                await guild_conf.function_calling_functions.set(enabled_tools)
            if enable_master:
                await guild_conf.function_calling.set(True)
        else:
            remove_set = set(tool_names)
            updated = [name for name in enabled_tools if name not in remove_set]
            changed = len(updated) != len(enabled_tools)
            if changed:
                enabled_tools = updated
                await guild_conf.function_calling_functions.set(enabled_tools)

        return changed, enabled_tools


async def mutate_guild_mcp_server(
    config: Config,
    guild: discord.Guild,
    name: str,
    enabled: bool,
    *,
    enable_master: bool = False,
    services=None,
) -> tuple[bool, str | None]:
    """Enable or disable an MCP server for *guild* under the per-guild lock.

    Returns ``(changed, error_message)``.
    """
    async with guild_tool_settings_lock(guild.id):
        servers = await config.mcp_servers() or {}
        if name not in servers:
            return False, f"Unknown MCP server `{truncate_text(name)}`."

        guild_conf = config.guild(guild)
        enabled_servers: list[str] = list(await guild_conf.mcp_enabled_servers() or [])

        if enabled:
            changed = name not in enabled_servers
            if changed:
                enabled_servers.append(name)
                await guild_conf.mcp_enabled_servers.set(enabled_servers)
            if enable_master:
                await guild_conf.function_calling.set(True)
            return changed, None

        changed = name in enabled_servers
        if changed:
            await guild_conf.mcp_enabled_servers.set(
                [server for server in enabled_servers if server != name]
            )
        if services is not None:
            await services.mcp.invalidate(guild.id, name)
        return changed, None


class FunctionsGroupMixin(MixinMeta):
    @aiuser.group(name="tools", aliases=["functions"])
    @checks.is_owner()
    async def functions(self, ctx: commands.Context):
        """Configure tools the model can use

        (All subcommands are per server)
        """


# Module-level alias of the group stub so sibling settings modules can write
# `@functions.command(...)` at class-body time.
functions = FunctionsGroupMixin.functions


class FunctionToggleHelperMixin(MixinMeta):
    async def set_function_group(
        self,
        ctx: commands.Context,
        tool_names: list,
        embed_title: str,
        enabled: bool,
    ):
        """Enable or disable a group of related tools for the guild.

        Args:
            ctx: Redbot command invocation context.
            tool_names: List of internal function/tool identifiers to toggle together.
            embed_title: Human friendly title for the resulting embed.
            enabled: Whether the tools should be enabled.
        """
        await mutate_guild_tools(
            self.config,
            ctx.guild,
            tool_names,
            enabled,
            enable_master=enabled,
        )

        embed = discord.Embed(
            title=f"{embed_title} tool is now:",
            description="Enabled" if enabled else "Disabled",
            color=await ctx.embed_color(),
        )
        return await ctx.send(embed=embed)

    async def show_function_group(
        self, ctx: commands.Context, tool_names: list, embed_title: str
    ):
        enabled_tools: list = await self.config.guild(
            ctx.guild
        ).function_calling_functions()
        enabled = all(name in enabled_tools for name in tool_names)
        return await ctx.maybe_send_embed(
            f"{embed_title} tool: `{'Enabled' if enabled else 'Disabled'}`"
        )
