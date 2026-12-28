from __future__ import annotations

import asyncio
import logging
import os
from datetime import datetime
from typing import Any

import discord
from redbot.core import Config, app_commands, commands
from redbot.core.bot import Red
from redbot.core.data_manager import cog_data_path

from aiuser.config.defaults import (
    DEFAULT_CHANNEL,
    DEFAULT_GLOBAL,
    DEFAULT_GUILD,
    DEFAULT_MEMBER,
    DEFAULT_ROLE,
)
from aiuser.config.model_info import (
    cancel_model_catalog_refresh,
    load_model_catalog_cache,
    schedule_model_catalog_refresh,
)
from aiuser.core.dispatch import handle_message, handle_slash_command
from aiuser.core.random_message_task import RandomMessageTask
from aiuser.core.reply_queue import cancel_reply_state_tasks
from aiuser.core.services import AIUserServices
from aiuser.dashboard.base import DashboardIntegration
from aiuser.providers.llm.codex.chatgpt import secure_token_store_permissions
from aiuser.providers.llm.openai_compatible.client import (
    get_openai_client,
    invalidate_openai_client,
)
from aiuser.providers.llm.openai_compatible.endpoints import (
    CUSTOM_ENDPOINT_TOKEN,
)
from aiuser.settings.base import Settings
from aiuser.types.abc import CompositeMetaClass

logger = logging.getLogger("red.bz_cogs.aiuser")
logging.getLogger("httpcore").setLevel(logging.WARNING)


class AIUser(
    DashboardIntegration,
    Settings,
    commands.Cog,
    metaclass=CompositeMetaClass,
):
    """
    Human-like Discord interactions powered by OpenAI (or compatible endpoints) for messages (and images).
    """

    __version__ = "3.2.3"

    def __init__(self, bot: Red):
        super().__init__()
        self.bot: Red = bot
        self.settings_lock = asyncio.Lock()
        self.endpoint_lock = asyncio.Lock()
        self.config = Config.get_conf(self, identifier=754070)
        self.services: AIUserServices | None = None
        self.random_task: RandomMessageTask | None = None

        self.config.register_member(**DEFAULT_MEMBER)
        self.config.register_role(**DEFAULT_ROLE)
        self.config.register_channel(**DEFAULT_CHANNEL)
        self.config.register_guild(**DEFAULT_GUILD)
        self.config.register_global(**DEFAULT_GLOBAL)

    async def cog_load(self):
        os.environ["TOKENIZERS_PARALLELISM"] = "false"

        # hide for better debugging experience
        logging.getLogger("urllib3.connectionpool").setLevel(logging.WARNING)
        logging.getLogger("openai._base_client").setLevel(logging.WARNING)
        logging.getLogger("aiosqlite").setLevel(logging.WARNING)
        logging.getLogger("hpack").setLevel(logging.WARNING)

        data_path = cog_data_path(self)
        if not load_model_catalog_cache(data_path):
            schedule_model_catalog_refresh()

        self.services = await AIUserServices.create(
            self.bot, self.config, data_path, cog=self
        )
        await get_openai_client(self.services)

        debug_guild_id = os.environ.get("AIUSER_DEBUG_GUILD")
        if debug_guild_id and debug_guild_id.isdigit():
            # for development: reset prompt start time for a test guild
            self.services.override_prompt_start_time[int(debug_guild_id)] = (
                datetime.now()  # noqa: DTZ005 - stored as a naive local timestamp by contract
            )

        self.random_task = RandomMessageTask(self.services)
        self.random_task.start()

    async def cog_unload(self):
        cancel_model_catalog_refresh()
        if self.random_task:
            await self.random_task.stop()
        if self.services:
            cancel_reply_state_tasks(self.services)
            if self.services.compaction_manager:
                await self.services.compaction_manager.close()
            if self.services.mcp:
                await self.services.mcp.close()
            await invalidate_openai_client(self.services)

    def format_help_for_context(self, ctx: commands.Context) -> str:
        pre_processed = super().format_help_for_context(ctx)
        return f"{pre_processed}\nCog Version: {self.__version__}"

    async def red_delete_data_for_user(self, *, requester: Any, user_id: int):
        for guild in self.bot.guilds:
            await self.config.member_from_ids(guild.id, user_id).clear()

        await self.services.consent.remove_user_data(user_id)

        await self.services.memories.delete_user_memories(user_id)

    @commands.Cog.listener()
    async def on_red_api_tokens_update(self, service_name: str, _):
        secure_token_store_permissions()
        if self.services and service_name in {
            "openai",
            "openrouter",
            CUSTOM_ENDPOINT_TOKEN,
        }:
            await invalidate_openai_client(self.services)

        if self.services and self.services.mcp:
            await self.services.mcp.tokens_updated(service_name)

    @app_commands.command(name="chat")
    @app_commands.describe(text="The prompt you want to send to the AI.")
    @app_commands.checks.cooldown(1, 30)
    @app_commands.checks.cooldown(1, 5, key=None)
    async def slash_command(
        self,
        inter: discord.Interaction,
        *,
        text: app_commands.Range[str, 1, 2000],
    ):
        """Talk directly to this bot's AI. Ask it anything you want!"""
        if self.services is None:
            return await inter.response.send_message(
                ":warning: aiuser is still loading, try again shortly.",
                ephemeral=True,
            )
        await handle_slash_command(self.services, inter, text)

    @commands.Cog.listener()
    async def on_message_without_command(self, message: discord.Message):
        if self.services is None:
            return
        await handle_message(self.services, message)
