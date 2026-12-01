from __future__ import annotations

import asyncio
import io
import logging
import random
import time
from copy import copy

import aiohttp
import discord
from redbot.core import commands

from aimage.abc import MixinMeta
from aimage.apis.response import ImageResponse
from aimage.common.helpers import delete_button_after, send_response
from aimage.common.params import ImageGenParams
from aimage.views.image_actions import ImageActions

logger = logging.getLogger("red.bz_cogs.aimage")


class ImageHandler(MixinMeta):
    async def _can_imagine(
        self, message: discord.Message, author: discord.abc.User
    ) -> bool:
        command = self.bot.get_command("imagine")
        if command is None:
            return False
        command_message = copy(message)
        command_message.author = author
        prefix = await self.bot.get_prefix(command_message)
        if isinstance(prefix, list):
            prefix = prefix[0]
        command_message.content = prefix + "imagine"
        ctx = await self.bot.get_context(command_message)
        try:
            return await command.can_run(
                ctx, check_all_parents=True, change_permission_state=False
            )
        except commands.CommandError:
            return False

    async def _check_image_interaction(
        self, interaction: discord.Interaction, *, generate: bool = True
    ) -> bool:
        message = interaction.message
        if interaction.type == discord.InteractionType.application_command:
            message = (await self.bot.get_context(interaction)).message
        if message is None or not await self._can_imagine(message, interaction.user):
            await interaction.response.send_message(
                "You do not have permission to do this.", ephemeral=True
            )
            return False
        if not generate:
            return True
        if self.generating.get(interaction.user.id):
            await interaction.response.send_message(
                ":warning: Wait for your current image to finish generating.",
                ephemeral=True,
            )
            return False
        retry_after = self.generation_cooldown.update_rate_limit(time.monotonic())
        if retry_after is None:
            return True
        await interaction.response.send_message(
            f":warning: Try again in {retry_after:.1f} seconds.", ephemeral=True
        )
        return False

    async def _execute_image_generation(
        self,
        context: commands.Context | discord.Interaction,
        payload: dict | None = None,
        params: ImageGenParams = None,
        generate_method: str = "generate_image",
    ):
        if not isinstance(context, discord.Interaction):
            await context.message.add_reaction("⏳")

        guild = context.guild
        user = (
            context.user if isinstance(context, discord.Interaction) else context.author
        )

        if self.generating[user.id]:
            content = ":warning: You must wait for your current image to finish generating before you can request a new one."
            return await send_response(context, content=content, ephemeral=True)

        prompt = params.prompt if params else payload.get("prompt", "")

        if await self._contains_blacklisted_word(guild, prompt):
            return await send_response(
                context, content=":warning: Prompt contains blacklisted words!"
            )

        if not isinstance(context, discord.Interaction):
            retry_after = self.generation_cooldown.update_rate_limit(time.monotonic())
            if retry_after is not None:
                return await send_response(
                    context,
                    content=f":warning: Try again in {retry_after:.1f} seconds.",
                    ephemeral=True,
                )

        try:
            self.generating[user.id] = True
            if (
                not isinstance(context, discord.Interaction)
                and not self.autocomplete_cache[guild.id]
            ):
                asyncio.create_task(self._update_autocomplete_cache(context))
            api = await self.get_api_instance(context)
            generate_func = getattr(api, generate_method)
            response: ImageResponse = await generate_func(params, payload)
        except ValueError as error:
            return await send_response(
                context, content=f":warning: Invalid parameter: {error}", ephemeral=True
            )
        except aiohttp.ClientResponseError:
            logger.exception(f"Failed request in host {guild.id}")
            return await send_response(
                context,
                content=":warning: Timed out! Bad response from host!",
                ephemeral=True,
            )
        except aiohttp.ClientConnectorError:
            logger.exception(f"Failed request in server {guild.id}")
            return await send_response(
                context,
                content=":warning: Timed out! Could not reach host!",
                ephemeral=True,
            )
        except NotImplementedError:
            return await send_response(
                context,
                content=":warning: This method is not supported by the host!",
                ephemeral=True,
            )
        except Exception:
            logger.exception(f"Failed request in server {guild.id}")
            return await send_response(
                context, content=":warning: Something went wrong!", ephemeral=True
            )
        finally:
            self.generating[user.id] = False

        if (
            response.is_nsfw
            and not await self.config.guild(guild).allow_nsfw()
            and not await self.config.guild(guild).nsfw_blurred()
        ):
            return await send_response(
                context,
                content=f"🔞 {user.mention} generated a possible NSFW image with prompt: `{prompt}`",
                allowed_mentions=discord.AllowedMentions.none(),
            )

        maxsize = await self.config.guild(context.guild).max_img2img()
        file = discord.File(
            io.BytesIO(response.data), filename=f"image.{response.extension}"
        )
        view = ImageActions(
            self, response.info_string, response.payload, user, context.channel, maxsize
        )
        msg = await send_response(context, file=file, view=view)
        asyncio.create_task(delete_button_after(msg))

        if random.random() > 0.51:  # update only half the time
            asyncio.create_task(self._update_autocomplete_cache(context))

        imagescanner = self.bot.get_cog("ImageScanner")
        if (
            imagescanner
            and response.extension == "png"
            and context.channel.id in imagescanner.scan_channels
        ):
            imagescanner.image_cache[msg.id] = (
                {0: response.info_string},
                {0: response.data},
            )
            await msg.add_reaction("🔎")

    async def generate_image(
        self,
        context: commands.Context | discord.Interaction,
        payload: dict | None = None,
        params: ImageGenParams = None,
    ):
        await self._execute_image_generation(context, payload, params, "generate_image")

    async def generate_img2img(
        self,
        context: discord.Interaction,
        payload: dict | None = None,
        params: ImageGenParams = None,
    ):
        await self._execute_image_generation(
            context, payload, params, "generate_img2img"
        )

    async def _contains_blacklisted_word(self, guild: discord.Guild, prompt: str):
        blacklist = await self.config.guild(guild).words_blacklist()
        return any(word in prompt.lower() for word in blacklist)
