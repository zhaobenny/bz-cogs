import json
import logging
import re

import discord
import tiktoken
from redbot.core import checks, commands
from redbot.core.utils.chat_formatting import box, pagify
from redbot.core.utils.menus import SimpleMenu

from aiuser.config.defaults import DEFAULT_REMOVE_PATTERNS
from aiuser.settings._groups import aiuser
from aiuser.settings.utilities import (
    MAX_PAGE_ROWS,
    ConfirmationOutcome,
    confirm_pending,
)
from aiuser.types.abc import MixinMeta
from aiuser.utils.utilities import truncate_text

logger = logging.getLogger("red.bz_cogs.aiuser")


class ResponseSettings(MixinMeta):
    @aiuser.group(name="response")
    @checks.admin_or_permissions(manage_guild=True)
    async def response(self, _):
        """Change settings used for generated responses

        (All subcommands are per server)
        """

    @response.group(name="filters", aliases=["removelist"], invoke_without_command=True)
    async def filters(self, ctx: commands.Context):
        """Show the current regex patterns of strings to removed from responses"""
        removelist_regexes = await self.config.guild(ctx.guild).removelist_regexes()
        if not removelist_regexes:
            return await ctx.maybe_send_embed("The list of regex patterns is empty.")

        pages = []

        formatted_list = [
            f"{i + 1}. {pattern}" for i, pattern in enumerate(removelist_regexes)
        ]
        formatted_list = "\n".join(formatted_list)
        for text in pagify(formatted_list, page_length=888):
            page = discord.Embed(
                title=f"List of regexes patterns to remove in bot responses in {ctx.guild.name}",
                description=box(text),
                color=await ctx.embed_color(),
            )
            pages.append(page)

        if len(pages) == 1:
            return await ctx.send(embed=pages[0])

        for i, page in enumerate(pages):
            page.set_footer(text=f"Page {i + 1} of {len(pages)}")

        return await SimpleMenu(pages).start(ctx)

    @filters.command(name="add")
    async def removelist_add(self, ctx: commands.Context, *, regex_pattern: str):
        """Add a regex pattern to the list of patterns to remove from responses"""
        try:
            re.compile(regex_pattern)
        except re.error:
            return await ctx.maybe_send_embed(
                "Sorry, but that regex pattern seems to be invalid."
            )

        removelist_regexes = await self.config.guild(ctx.guild).removelist_regexes()

        if regex_pattern not in removelist_regexes:
            removelist_regexes.append(regex_pattern)
            await self.config.guild(ctx.guild).removelist_regexes.set(
                removelist_regexes
            )
            await ctx.maybe_send_embed(
                f"The regex pattern `{truncate_text(regex_pattern)}` has been added to the list."
            )
        else:
            await ctx.maybe_send_embed(
                f"The regex pattern `{truncate_text(regex_pattern)}` is already in the list of regex patterns."
            )

    @filters.command(name="remove")
    async def removelist_remove(self, ctx: commands.Context, *, number: int):
        """Remove a regex pattern (by number) from the list"""
        removelist_regexes = await self.config.guild(ctx.guild).removelist_regexes()
        if not (1 <= number <= len(removelist_regexes)):
            return await ctx.maybe_send_embed("Invalid number.")
        removed_regex = removelist_regexes.pop(number - 1)
        await self.config.guild(ctx.guild).removelist_regexes.set(removelist_regexes)
        await ctx.maybe_send_embed(
            f"The regex pattern `{truncate_text(removed_regex)}` has been removed from the list."
        )

    @filters.command(name="reset")
    async def removelist_reset(self, ctx: commands.Context):
        """Reset the list of regexes to default"""
        embed = discord.Embed(
            title="Are you sure?",
            description="This will reset this server's response filters to default.",
            color=await ctx.embed_color(),
        )
        confirmed, confirm = await confirm_pending(ctx, embed, timeout=10.0)
        if confirmed is not ConfirmationOutcome.CONFIRMED:
            return

        await self.config.guild(ctx.guild).removelist_regexes.set(
            DEFAULT_REMOVE_PATTERNS
        )
        return await confirm.edit(
            embed=discord.Embed(
                title="Response filters reset.", color=await ctx.embed_color()
            )
        )

    @response.group(
        name="weights", aliases=["logit_bias", "bias"], invoke_without_command=True
    )
    @checks.admin_or_permissions(manage_guild=True)
    async def weights(self, ctx: commands.Context):
        """
        Show weights
        """
        weights = await self.config.guild(ctx.guild).weights()
        weights = {} if weights is None else json.loads(weights)
        if not weights:
            return await ctx.maybe_send_embed(":warning: No weights set.")
        embed = discord.Embed(title="Weights Used", color=await ctx.embed_color())
        try:
            encoding = tiktoken.encoding_for_model(
                await self.config.guild(ctx.guild).model()
                or await self.config.default_model()
            )
        except KeyError:
            return await ctx.maybe_send_embed(
                ":warning: Unsupported model for tokenization"
            )
        weights = {
            encoding.decode([int(token)]): weight for token, weight in weights.items()
        }
        weights = {key.strip().lower(): value for key, value in weights.items()}
        for word, weight in weights.items():
            embed.add_field(name=word, value=weight, inline=False)
        await ctx.send(embed=embed)

    @weights.command(name="add")
    async def set_weight(self, ctx: commands.Context, word: str, weight: int):
        """
        Sets weight for a specific word

        Will also use all possible tokens for a word when setting weight
        See [https://platform.openai.com/tokenizer](https://platform.openai.com/tokenizer) for detailed text to token conversion.

        *Arguments*
        - `word` The word to set weight for
        - `weight` The weight to set (`-100` to `100`)
        """

        custom_parameters = await self.config.guild(ctx.guild).parameters()
        if custom_parameters:
            custom_parameters = json.loads(custom_parameters)
            if custom_parameters.get("logit_bias"):
                return await ctx.maybe_send_embed(
                    ":warning: Logit bias already set. Please remove logit bias from custom parameters first."
                )

        model = (
            await self.config.guild(ctx.guild).model()
            or await self.config.default_model()
        )
        try:
            encoding = tiktoken.encoding_for_model(model)
        except KeyError:
            return await ctx.maybe_send_embed(
                ":warning: Unsupported model, please use custom parameters instead."
            )

        if weight < -100 or weight > 100:
            return await ctx.maybe_send_embed(
                ":warning: Weight must be between -100 and 100"
            )

        tokens = encoding.encode(word)
        if len(tokens) > 1:
            token_str = [encoding.decode([token]) for token in tokens]
            embed = discord.Embed(
                title=f":warning: Unable to set weight for `{word}`",
                color=await ctx.embed_color(),
            )
            embed.add_field(
                name=f"`{word}` is multiple tokens.\nThis means in order to modify the weight for `{word}`, all the following strings will need separate weights:",
                value=f"```{token_str}```",
                inline=False,
            )
            embed.add_field(
                name="Helpful Resource",
                value="For better details on tokenization, go [here](https://platform.openai.com/tokenizer).",
            )
            return await ctx.send(embed=embed)
        else:
            tokens = await self.get_all_tokens(word, encoding)
            weights = await self.config.guild(ctx.guild).weights()
            weights = {} if weights is None else json.loads(weights)
            for token in tokens:
                weights[token] = weight
            await self.config.guild(ctx.guild).weights.set(json.dumps(weights))
            embed = discord.Embed(
                title=f"Weight for `{word}` set to `{weight}`",
                color=await ctx.embed_color(),
            )
            return await ctx.send(embed=embed)

    @weights.command(name="remove", aliases=["delete"])
    async def remove_weight(self, ctx: commands.Context, word: str):
        """
        Removes weight for a specific word

        *Arguments*
            - `word` The word to remove
        """
        try:
            encoding = tiktoken.encoding_for_model(
                await self.config.guild(ctx.guild).model()
                or await self.config.default_model()
            )
        except KeyError:
            return await ctx.maybe_send_embed(
                ":warning: Unsupported model for tokenization"
            )
        weights = await self.config.guild(ctx.guild).weights()
        weights = {} if weights is None else json.loads(weights)

        token = encoding.encode(word)
        if len(token) == 1:
            if str(token[0]) not in weights:
                return await ctx.maybe_send_embed(
                    ":warning: Word not found in weights."
                )
        else:
            return await ctx.maybe_send_embed(
                ":warning: Word is multiple tokens? Please check [p]aiuser response weights list"
            )

        tokens = await self.get_all_tokens(word, encoding)
        for token in tokens:
            weights.pop(str(token))
        await self.config.guild(ctx.guild).weights.set(json.dumps(weights))
        embed = discord.Embed(
            title=f"Weight for `{word}` removed.", color=await ctx.embed_color()
        )
        return await ctx.send(embed=embed)

    async def get_all_tokens(self, word: str, encoding: tiktoken.Encoding):
        """
        Returns all possible tokens for a word
        """
        tokens = set()

        def append_token_if_single(token):
            encoded_token = encoding.encode(token)
            if len(encoded_token) == 1:
                tokens.add(encoded_token[0])

        append_token_if_single(word)
        append_token_if_single(word.lower())
        append_token_if_single(word.upper())
        append_token_if_single(word.capitalize())
        append_token_if_single(" " + word)
        append_token_if_single(" " + word.lower())
        append_token_if_single(" " + word.capitalize())
        append_token_if_single(" " + word.upper())
        return list(tokens)

    @response.group(name="parameters", invoke_without_command=True)
    @checks.is_owner()
    async def custom_parameters(self, ctx: commands.Context):
        """Show custom endpoint parameters"""
        color = await ctx.embed_color()
        parameters = await self.config.guild(ctx.guild).parameters()
        if parameters is None:
            embed = discord.Embed(
                title="Custom parameters",
                description="No custom parameters set.",
                color=color,
            )
            return await ctx.send(embed=embed)

        try:
            data = json.loads(parameters)
        except (TypeError, json.JSONDecodeError):
            return await ctx.maybe_send_embed(
                ":warning: Stored custom parameters contain invalid JSON. "
                f"Use `{ctx.clean_prefix}aiuser response parameters set` or `clear`."
            )

        if not isinstance(data, dict):
            return await ctx.maybe_send_embed(
                ":warning: Stored custom parameters must be a JSON object. "
                f"Use `{ctx.clean_prefix}aiuser response parameters set` or `clear`."
            )

        if not data:
            embed = discord.Embed(
                title="Custom parameters",
                description="No custom parameters set.",
                color=color,
            )
            return await ctx.send(embed=embed)

        formatted = json.dumps(data, indent=2).replace("```", "``\u200b`")
        lines = formatted.split("\n")
        pages = [
            discord.Embed(
                title="Custom parameters",
                description=box(page, lang="json"),
                color=color,
            )
            for start in range(0, len(lines), MAX_PAGE_ROWS)
            for page in pagify(
                "\n".join(lines[start : start + MAX_PAGE_ROWS]), page_length=1800
            )
        ]
        if len(pages) == 1:
            return await ctx.send(embed=pages[0])
        for index, page in enumerate(pages, start=1):
            page.set_footer(text=f"Page {index} of {len(pages)}")
        return await SimpleMenu(pages).start(ctx)

    @custom_parameters.command(name="set")
    async def set_custom_parameters(self, ctx: commands.Context, *, json_block: str):
        """Set custom endpoint parameters using a JSON code block"""
        if not json_block.startswith("```"):
            return await ctx.maybe_send_embed(
                ":warning: Please provide the parameters in a JSON code block."
            )

        json_block = json_block.replace("```json", "").replace("```", "")

        try:
            data = json.loads(json_block)
        except json.JSONDecodeError:
            return await ctx.maybe_send_embed(":warning: Invalid JSON format!")
        if not isinstance(data, dict):
            return await ctx.maybe_send_embed(
                ":warning: Parameters must be a JSON object."
            )

        blacklist = ["model", "messages", "stream"]

        invalid_keys = [key for key in data if key in blacklist]
        if invalid_keys:
            invalid_keys_str = ", ".join([f"`{key}`" for key in invalid_keys])
            return await ctx.maybe_send_embed(
                f':warning: Invalid JSON! Please remove "{invalid_keys_str}" key from your JSON.'
            )

        if data.get("logit_bias") and await self.config.guild(ctx.guild).weights():
            embed = discord.Embed(
                title="Existing logit bias found!",
                description="Wipe existing logit bias (from [p]aiuser response weights)?",
            )
            confirmed, confirm = await confirm_pending(ctx, embed)
            if confirmed is not ConfirmationOutcome.CONFIRMED:
                return
            await confirm.edit(
                content="Overwritten existing weights.", embed=None, view=None
            )
            await self.config.guild(ctx.guild).weights.set(None)

        await self.config.guild(ctx.guild).parameters.set(json.dumps(data))
        return await ctx.maybe_send_embed("Custom endpoint parameters updated.")

    @custom_parameters.command(name="clear")
    async def custom_parameters_clear(self, ctx: commands.Context):
        """Clear custom endpoint parameters"""
        await self.config.guild(ctx.guild).parameters.set(None)
        return await ctx.maybe_send_embed("Custom endpoint parameters cleared.")
