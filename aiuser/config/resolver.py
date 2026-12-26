from __future__ import annotations

import logging
from typing import Any

import discord
from redbot.core import Config, commands

from aiuser.config.defaults import DEFAULT_PROMPT
from aiuser.types.enums import ReplyMode

logger = logging.getLogger("red.bz_cogs.aiuser")


class ScopedConfigResolver:
    """The single source of truth for scoped setting resolution.

    Precedence: member > role > channel > guild.

    - ``None`` is the only unset sentinel; resolution falls through to the next
      broader scope only when a scoped value is ``None``.
    - Falsy values like ``0`` and ``False`` are explicit overrides. Empty
      containers behave the same way for settings that support them, so scoped
      defaults should stay ``None`` when fallback is desired.
    - When a member has several roles with a configured override, the
      highest-positioned role wins.
    - Member/role scopes only apply to real :class:`discord.Member` objects;
      webhook/user authors skip straight to the channel scope.
    """

    def __init__(self, config: Config):
        self.config = config

    @staticmethod
    def ordered_roles(member: discord.Member) -> list[discord.Role]:
        return sorted(
            member.roles,
            key=lambda role: (getattr(role, "position", 0), role.id),
            reverse=True,
        )

    async def get_role_override(
        self, member: discord.Member, attr_name: str
    ) -> Any | None:
        """Return the highest-positioned configured role override, if any."""
        configured_role_ids = set(await self.config.all_roles())
        if not configured_role_ids:
            return None

        roles = self.ordered_roles(member)
        for role in roles:
            if role.id not in configured_role_ids:
                continue
            value = await getattr(self.config.role(role), attr_name)()
            if value is not None:
                return value
        return None

    async def resolve(
        self,
        attr_name: str,
        *,
        guild: discord.Guild,
        channel: discord.abc.GuildChannel | None = None,
        member: discord.abc.User | None = None,
    ) -> Any:
        if isinstance(member, discord.Member):
            member_value = await getattr(self.config.member(member), attr_name)()
            if member_value is not None:
                return member_value

            role_value = await self.get_role_override(member, attr_name)
            if role_value is not None:
                return role_value

        if channel is not None:
            channel_value = await getattr(self.config.channel(channel), attr_name)()
            if channel_value is not None:
                return channel_value

        return await getattr(self.config.guild(guild), attr_name)()

    async def resolve_reply_mode(
        self,
        *,
        guild: discord.Guild,
        channel: discord.abc.GuildChannel | None = None,
    ) -> ReplyMode:
        """Resolve reply mode at channel > guild scope."""
        target = channel.parent if isinstance(channel, discord.Thread) else channel
        raw = await self.resolve("reply_mode", guild=guild, channel=target)
        return ReplyMode.from_raw(raw)

    async def resolve_prompt(
        self,
        *,
        guild: discord.Guild,
        channel: discord.abc.GuildChannel | None = None,
        member: discord.abc.User | None = None,
    ) -> str:
        """Resolve the system prompt: member > role > channel > guild > global > default."""
        scoped = await self.resolve(
            "custom_text_prompt", guild=guild, channel=channel, member=member
        )
        return scoped or await self.config.custom_text_prompt() or DEFAULT_PROMPT

    async def resolve_for_ctx(self, attr_name: str, ctx: commands.Context) -> Any:
        return await self.resolve(
            attr_name,
            guild=ctx.guild,
            channel=ctx.channel,
            member=getattr(ctx, "author", None),
        )

    async def resolve_for_message(
        self, attr_name: str, message: discord.Message
    ) -> Any:
        return await self.resolve(
            attr_name,
            guild=message.guild,
            channel=message.channel,
            member=message.author,
        )
