from __future__ import annotations

import asyncio
import re
from enum import Enum, auto
from typing import Optional, Union

import discord
import tiktoken
from emoji import EMOJI_DATA
from redbot.core import checks, commands
from redbot.core.utils.menus import SimpleMenu, start_adding_reactions
from redbot.core.utils.predicates import ReactionPredicate

DEFAULT_LLM_MODEL = "gpt-4o-mini"
CHANNEL_MENTION_OR_ID_PATTERN = re.compile(r"(?:<#(\d{15,25})>|(\d{15,25}))")


class ClientPhase(Enum):
    UNAVAILABLE = auto()
    CONFIGURING = auto()
    READY = auto()
    FAILED = auto()


class ConsentDecision(Enum):
    UNDECIDED = auto()
    OPTED_IN = auto()
    OPTED_OUT = auto()


class Settings:
    MATCH_DISCORD_EMOJI_REGEX = r"<a?:[A-Za-z0-9]+:[0-9]+>"

    @commands.group(name="aiemote", alias=["ai_emote"])
    @checks.admin_or_permissions(manage_guild=True)
    async def aiemote(self, _):
        """Totally not glorified sentiment analysis™

        Picks a reaction for a message using gpt-4o-mini

        To get started, please add a channel to the whitelist with:
        `[p]aiemote allow <#channel>`
        """

    @aiemote.command(name="whitelist")
    @checks.admin_or_permissions(manage_guild=True)
    async def whitelist_list(self, ctx: commands.Context):
        """List all channels in the whitelist"""
        whitelist = self.whitelist.get(ctx.guild.id, [])
        if not whitelist:
            return await ctx.send("No channels in whitelist")
        embed = discord.Embed(title="Whitelist", color=await ctx.embed_color())
        embed.add_field(
            name="Channels",
            value="\n".join(
                channel.mention
                if (channel := ctx.guild.get_channel_or_thread(channel_id))
                else f"Unknown channel (`{channel_id}`)"
                for channel_id in whitelist
            ),
        )
        await ctx.send(embed=embed)

    @aiemote.command(name="allow", aliases=["add"])
    @checks.admin_or_permissions(manage_guild=True)
    async def whitelist_add(self, ctx: commands.Context, channel: discord.TextChannel):
        """Add a channel to the whitelist

        *Arguments*
        - `<channel>` The mention of channel
        """
        whitelist = self.whitelist.get(ctx.guild.id, [])
        if channel.id in whitelist:
            return await ctx.send("Channel already in whitelist")
        whitelist.append(channel.id)
        self.whitelist[ctx.guild.id] = whitelist
        await self.config.guild(ctx.guild).whitelist.set(whitelist)
        return await ctx.tick(message="✅ Channel added to whitelist")

    @aiemote.command(name="remove", aliases=["rm"])
    @checks.admin_or_permissions(manage_guild=True)
    async def whitelist_remove(
        self,
        ctx: commands.Context,
        channel: Union[discord.TextChannel, str],  # noqa: UP007 - Red evaluates command annotations on Python 3.9
    ):
        """Remove a channel from the whitelist

        *Arguments*
        - `<channel>` The mention or ID of channel
        """
        if isinstance(channel, str):
            match = CHANNEL_MENTION_OR_ID_PATTERN.fullmatch(channel.strip())
            if not match:
                return await ctx.send(
                    "Invalid channel. Provide a channel mention or ID."
                )
            channel_id = int(match.group(1) or match.group(2))
        else:
            channel_id = channel.id
        whitelist = self.whitelist.get(ctx.guild.id, [])
        if channel_id not in whitelist:
            return await ctx.send("Channel not in whitelist")
        whitelist.remove(channel_id)
        self.whitelist[ctx.guild.id] = whitelist
        await self.config.guild(ctx.guild).whitelist.set(whitelist)
        return await ctx.tick(message="✅ Channel removed from whitelist")

    async def _get_guild_member_count(self, guild: discord.Guild) -> int | None:
        if self.bot.intents.members and guild.member_count is not None:
            return guild.member_count
        try:
            fetched_guild = await self.bot.fetch_guild(guild.id, with_counts=True)
        except discord.HTTPException:
            return None
        return fetched_guild.approximate_member_count

    @aiemote.command(name="optinbydefault", alias=["optindefault"])
    @checks.admin_or_permissions(manage_guild=True)
    async def optin_by_default(self, ctx: commands.Context):
        """Toggles whether users are opted in by default in this server

        This command is disabled for servers with more than 150 members
        (uses Discord's approximate member count when the Server Members
        intent is disabled).
        """
        value = not await self.config.guild(ctx.guild).optin_by_default()
        if value:
            member_count = await self._get_guild_member_count(ctx.guild)
            if member_count is None:
                return await ctx.send(
                    "Could not verify the server's member count. Please try again later."
                )
            if member_count > 150:
                return await ctx.send(
                    "You cannot enable this setting for servers with more than 150 members."
                )
        await self.config.guild(ctx.guild).optin_by_default.set(value)
        embed = discord.Embed(
            title="Users are now opted in by default in this server:",
            description=f"{value}",
            color=await ctx.embed_color(),
        )
        return await ctx.send(embed=embed)

    @aiemote.command(name="optin")
    async def optin_user(self, ctx: commands.Context):
        """Opt in of sending your chat messages to an external LLM provider (bot-wide)

        This will allow the bot to react to your messages
        """
        async with self.consent_lock:
            if self.consent_decisions.get(ctx.author.id) is ConsentDecision.OPTED_IN:
                return await ctx.send("You are already opted in bot-wide")
            self.consent_decisions[ctx.author.id] = ConsentDecision.OPTED_IN
            await self.config.optin.set(
                [
                    uid
                    for uid, decision in self.consent_decisions.items()
                    if decision is ConsentDecision.OPTED_IN
                ]
            )
            await self.config.optout.set(
                [
                    uid
                    for uid, decision in self.consent_decisions.items()
                    if decision is ConsentDecision.OPTED_OUT
                ]
            )
        await ctx.send("You are now opted in bot-wide")

    @aiemote.command(name="optout")
    async def optout_user(self, ctx: commands.Context):
        """Opt out of sending your chat messages to an external LLM provider (bot-wide)."""
        async with self.consent_lock:
            if self.consent_decisions.get(ctx.author.id) is ConsentDecision.OPTED_OUT:
                return await ctx.send("You are already opted out")
            self.consent_decisions[ctx.author.id] = ConsentDecision.OPTED_OUT
            await self.config.optin.set(
                [
                    uid
                    for uid, decision in self.consent_decisions.items()
                    if decision is ConsentDecision.OPTED_IN
                ]
            )
            await self.config.optout.set(
                [
                    uid
                    for uid, decision in self.consent_decisions.items()
                    if decision is ConsentDecision.OPTED_OUT
                ]
            )
        await ctx.send("You are now opted out bot-wide")

    @commands.group(name="aiemoteowner", alias=["ai_emote_admin"])
    @checks.is_owner()
    async def aiemote_owner(self, _):
        """Owner only commands for aiemote"""

    async def _paginate_models(self, ctx: commands.Context, models: list):
        if not models:
            return await ctx.send("No models available or an error occurred.")

        pagified_models = [models[i : i + 10] for i in range(0, len(models), 10)]
        menu_pages = []

        for models_page in pagified_models:
            embed = discord.Embed(
                title="Available Models",
                color=await ctx.embed_color(),
            )
            embed.description = "\n".join([f"`{model}`" for model in models_page])
            menu_pages.append(embed)

        if not menu_pages:
            return await ctx.send("No models found.")

        if len(menu_pages) == 1:
            return await ctx.send(embed=menu_pages[0])
        else:
            for i, page in enumerate(menu_pages):
                page.set_footer(text=f"Page {i + 1} of {len(menu_pages)}")
            return await SimpleMenu(menu_pages).start(ctx)

    async def _get_decision_models(self):
        if (
            self.aclient.base_url.host == "api.typesafe.ai"
            and self.aclient.base_url.scheme == "https"
        ):
            return {"jev-latest", "jev-preview"}
        if (
            self.aclient.base_url.host != "openrouter.ai"
            or self.aclient.base_url.scheme != "https"
        ):
            return set()
        models = await self.aclient.models.list(
            extra_query={"output_modalities": "decisions"}
        )
        return {model.id for model in models.data}

    @aiemote_owner.command(name="model")
    @checks.is_owner()
    async def set_llm_model(
        self,
        ctx: commands.Context,
        *,
        model_name: Optional[str] = None,  # noqa: UP045 - Red evaluates command annotations on Python 3.9
    ):
        """Sets the global LLM model for AIEmote reactions.

        Provide a model name or use `list` to see available models.
        If no model name is given, lists available models.
        """
        await ctx.message.add_reaction("🔄")
        try:
            decision_models = await self._get_decision_models()
            if (
                self.aclient.base_url.host == "api.typesafe.ai"
                and self.aclient.base_url.scheme == "https"
            ):
                available_models = sorted(decision_models)
                if model_name and re.fullmatch(r"jev-\d+\.\d+\.\d+", model_name):
                    available_models.append(model_name)
            else:
                res = await self.aclient.models.list()
                available_models = sorted(
                    {model.id for model in res.data} | decision_models
                )
        finally:
            await ctx.message.remove_reaction("🔄", ctx.me)

        if not model_name or model_name.lower() == "list":
            return await self._paginate_models(ctx, available_models)

        if model_name not in available_models:
            await ctx.send(
                f":warning: `{model_name}` is not in the list of available models. Please choose a valid model."
            )
            return await self._paginate_models(ctx, available_models)

        try:
            self.encoding = tiktoken.encoding_for_model(model_name)
        except KeyError:
            self.encoding = None

        await self.config.llm_model.set(model_name)
        self.llm_model = model_name

        embed = discord.Embed(
            title="The LLM is now set to:",
            description=f"`{self.llm_model}`",
            color=await ctx.embed_color(),
        )
        await ctx.send(embed=embed)

    @aiemote_owner.command()
    @checks.is_owner()
    async def endpoint(self, ctx: commands.Context, url: Optional[str]):  # noqa: UP045 - Red evaluates command annotations on Python 3.9
        """Sets a custom OpenAI-compatible endpoint or the TypeSafe decision API.

        **Arguments:**
        - `url`: The url to set the endpoint to.
        OR
        - `openai`, `openrouter`, `ollama`, `typesafe`: Endpoint shortcuts. (localhost for ollama)
        TypeSafe requires `[p]set api typesafe api_key,KEY`, then select a Jev model.
        """
        if url == "openrouter":
            url = "https://openrouter.ai/api/v1/"
        elif url == "typesafe":
            url = "https://api.typesafe.ai/v1/"
        elif url == "ollama":
            url = "http://localhost:11434/v1/"
        elif url in ["clear", "reset", "openai"]:
            url = None

        await ctx.message.add_reaction("🔄")
        try:
            async with self.client_lock:
                previous_url = await self.config.custom_openai_endpoint()
                self.client_phase = ClientPhase.CONFIGURING
                try:
                    await self.config.custom_openai_endpoint.set(url)
                    client = await self._configure_client()
                    self.client_phase = ClientPhase.CONFIGURING
                    # TypeSafe validates credentials on first request.
                    if not (
                        client.base_url.host == "api.typesafe.ai"
                        and client.base_url.scheme == "https"
                    ):
                        await client.models.list()
                    self.client_phase = ClientPhase.READY
                except asyncio.CancelledError:
                    await self.config.custom_openai_endpoint.set(previous_url)
                    await self._configure_client()
                    raise
                except Exception:  # noqa: BLE001
                    await self.config.custom_openai_endpoint.set(previous_url)
                    await self._configure_client()
                    return await ctx.send(
                        ":warning: Invalid endpoint. Please check logs for more information."
                    )
        finally:
            await ctx.message.remove_reaction("🔄", ctx.me)

        embed = discord.Embed(
            title="Bot Custom OpenAI endpoint", color=await ctx.embed_color()
        )

        if url:
            embed.description = f"Endpoint set to {url}."
            if url == "https://api.typesafe.ai/v1/":
                embed.description += (
                    f" Select a model with `{ctx.clean_prefix}aiemoteowner model jev-latest`."
                    " Credentials will be checked on the first decision request."
                )
            embed.set_footer(
                text="❗ Third party models may have undesirable results with this cog."
            )
        else:
            embed.description = "Endpoint reset back to official OpenAI endpoint."

        await ctx.send(embed=embed)

    @aiemote_owner.command(name="instruction", aliases=["extra_instruction", "extra"])
    @checks.is_owner()
    async def set_extra_instruction(
        self,
        ctx: commands.Context,
        *,
        instruction: Optional[str],  # noqa: UP045 - Red evaluates command annotations on Python 3.9
    ):
        """Add additonal (prompting) instruction for the langauge model when picking an emoji

        *Arguments*
        - `<instruction>` The extra instruction to use
        """
        if not instruction:
            await self.config.extra_instruction.set("")
        else:
            await self.config.extra_instruction.set(instruction)
        return await ctx.tick(message="✅ Extra instruction updated")

    async def check_valid_emoji(self, ctx: commands.Context, emoji):
        if emoji in EMOJI_DATA:
            return True
        if not bool(re.fullmatch(self.MATCH_DISCORD_EMOJI_REGEX, emoji)):
            await ctx.send("Invalid emoji!")
            return False
        emoji = discord.PartialEmoji.from_str(emoji)
        isBotEmoji = bool(
            discord.utils.get(self.bot.emojis, name=emoji.name, id=emoji.id)
        )
        if not isBotEmoji:
            await ctx.send(
                "Invalid emoji! Custom emojis must be usable by the bot itself"
            )
            return False
        return True

    async def add_emoji(self, ctx: commands.Context, emoji_list, emoji, description):
        if any(item["emoji"] == str(emoji) for item in emoji_list):
            await ctx.send("Emoji already in list")
            return False

        emoji_list.append({"description": description, "emoji": str(emoji)})
        return True

    async def remove_emoji(self, ctx: commands.Context, emoji_list, emoji):
        index = next(
            (i for i, item in enumerate(emoji_list) if item["emoji"] == str(emoji)), -1
        )
        if index == -1:
            await ctx.send("Emoji not in list")
            return False

        del emoji_list[index]
        return True

    @aiemote_owner.command(name="add")
    @checks.is_owner()
    async def add_global_emoji(self, ctx: commands.Context, emoji, *, description: str):
        """Add an emoji to the global list

        *Arguments*
        - `<emoji>` The emoji to add
        - `<description>` A description of the emoji to be used by OpenAI
        """
        if not await self.check_valid_emoji(ctx, emoji):
            return
        emojis = await self.config.global_emojis()
        if not emojis:
            emojis = []
        if await self.add_emoji(ctx, emojis, emoji, description):
            await self.config.global_emojis.set(emojis)
            await ctx.tick(message="✅ Global emoji added")

    @aiemote_owner.command(name="remove", aliases=["rm"])
    @checks.is_owner()
    async def remove_global_emoji(self, ctx: commands.Context, emoji):
        """Remove an emoji from the global list

        *Arguments*
        - `<emoji>` The emoji to remove
        """
        if not await self.check_valid_emoji(ctx, emoji):
            return

        emojis = await self.config.global_emojis()
        if await self.remove_emoji(ctx, emojis, emoji):
            await self.config.global_emojis.set(emojis)
            await ctx.tick(message="✅ Global emoji removed")

    async def create_emoji_embed(self, ctx, title: str, emojis: list):
        embeds = []
        chunk_size = 8

        if len(emojis) == 0:
            embed = discord.Embed(
                title=title, description="None", color=await ctx.embed_color()
            )
            embeds.append(embed)
            return embeds

        for i in range(0, len(emojis), chunk_size):
            embed = discord.Embed(title=title, color=await ctx.embed_color())

            chunk = emojis[i : i + chunk_size]
            for item in chunk:
                partial_emoji = discord.PartialEmoji.from_str(item["emoji"])
                emoji = str(partial_emoji)
                embed.add_field(name=emoji, value=item["description"], inline=False)

            embeds.append(embed)

        if len(embeds) > 1:
            for i, page in enumerate(embeds):
                page.set_footer(text=f"Page {i + 1} of {len(embeds)}")

        return embeds

    @aiemote_owner.command(name="config", aliases=["settings", "list", "conf"])
    @checks.is_owner()
    async def list_all_emoji(self, ctx: commands.Context):
        """List all emojis in the global list (and current server list)"""
        emojis = await self.config.global_emojis()
        globalembeds = await self.create_emoji_embed(ctx, "Global Emojis", emojis)
        emojis = await self.config.guild(ctx.guild).server_emojis()
        serverembeds = await self.create_emoji_embed(
            ctx, "Current Server-specific Emojis", emojis
        )
        settingsembed = discord.Embed(
            title="Main Settings", color=await ctx.embed_color()
        )
        settingsembed.add_field(
            name="Percent Chance", value=f"`{self.percent}%`", inline=False
        )
        settingsembed.add_field(
            name="Additonal Instruction",
            value=await self.config.extra_instruction() or "None",
            inline=False,
        )
        settingsembed.add_field(
            name="LLM Model", value=f"`{await self.config.llm_model()}`", inline=False
        )
        await ctx.send(embed=settingsembed)
        if len(globalembeds) > 1:
            await (SimpleMenu(globalembeds)).start(ctx)
        else:
            await ctx.send(embed=globalembeds[0])
        if len(serverembeds) > 1:
            await (SimpleMenu(serverembeds)).start(ctx)
        else:
            await ctx.send(embed=serverembeds[0])

    @aiemote_owner.command(name="reset")
    @checks.is_owner()
    async def reset_all_settings(self, ctx: commands.Context):
        """
        Reset *all* settings
        """
        embed = discord.Embed(
            title="Are you sure?",
            description="This will reset all settings to default! (Including ALL per server lists)",
            color=await ctx.embed_color(),
        )
        confirm = await ctx.send(embed=embed)
        start_adding_reactions(confirm, ReactionPredicate.YES_OR_NO_EMOJIS)
        pred = ReactionPredicate.yes_or_no(confirm, ctx.author)
        try:
            await ctx.bot.wait_for("reaction_add", timeout=10.0, check=pred)
        except asyncio.TimeoutError:
            return await confirm.edit(
                embed=discord.Embed(title="Cancelled.", color=await ctx.embed_color())
            )
        if pred.result is False:
            return await confirm.edit(
                embed=discord.Embed(title="Cancelled.", color=await ctx.embed_color())
            )
        else:
            async with self.client_lock:
                self.client_phase = ClientPhase.CONFIGURING
                try:
                    async with self.consent_lock:
                        await self.config.clear_all_guilds()
                        await self.config.clear_all_globals()
                        self.consent_decisions.clear()
                    self.whitelist = {}
                    self.percent = 50
                    self.llm_model = DEFAULT_LLM_MODEL
                    try:
                        self.encoding = tiktoken.encoding_for_model(DEFAULT_LLM_MODEL)
                    except KeyError:
                        self.encoding = None
                    await self._configure_client()
                except BaseException:
                    self.aclient = None
                    self.client_phase = ClientPhase.FAILED
                    raise
            return await confirm.edit(
                embed=discord.Embed(title="Cleared.", color=await ctx.embed_color())
            )

    @aiemote_owner.command(name="sadd")
    @checks.is_owner()
    async def add_server_emoji(self, ctx: commands.Context, emoji, *, description: str):
        """Add an emoji to this current server list

        *Arguments*
        - `<emoji>` The emoji to add
        - `<description>` A description of the emoji to be used by OpenAI
        """
        if not await self.check_valid_emoji(ctx, emoji):
            return
        emojis = await self.config.guild(ctx.guild).server_emojis()
        if not emojis:
            emojis = []
        if await self.add_emoji(ctx, emojis, emoji, description):
            await self.config.guild(ctx.guild).server_emojis.set(emojis)
            await ctx.tick(message="✅ Server emoji added")

    @aiemote_owner.command(name="sremove", aliases=["srm"])
    @checks.is_owner()
    async def remove_server_emoji(self, ctx: commands.Context, emoji):
        """Remove an emoji from this current server list

        *Arguments*
        - `<emoji>` The emoji to remove
        """
        if not await self.check_valid_emoji(ctx, emoji):
            return

        emojis = await self.config.guild(ctx.guild).server_emojis()
        if await self.remove_emoji(ctx, emojis, emoji):
            await self.config.guild(ctx.guild).server_emojis.set(emojis)
            await ctx.tick(message="✅ Server emoji removed")

    @aiemote_owner.command(name="percent")
    @checks.is_owner()
    async def set_percent(self, ctx: commands.Context, percent: int):
        """Set the chance that the bot will react to a message (for all servers bot is in)

        *Arguments*
        - `<percent>` The percent chance that the bot will react to a message
        """
        if percent < 0 or percent > 100:
            return await ctx.send("Invalid percent")
        self.percent = percent
        await self.config.percent.set(percent)
        return await ctx.tick(message="✅ Percent chance updated")
