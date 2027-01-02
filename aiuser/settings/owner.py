from __future__ import annotations

import json
import logging
from enum import Enum, auto
from io import BytesIO
from pathlib import Path
from typing import Optional

import discord
from openai import AuthenticationError
from redbot.core import checks, commands
from redbot.core.data_manager import cog_data_path

from aiuser.config.constants import OPENROUTER_API_V1_URL
from aiuser.config.defaults import DEFAULT_LLM_MODEL
from aiuser.providers.decision import (
    DECISION_PROVIDERS,
    resolve_decision_provider,
    resolve_decision_provider_name,
)
from aiuser.providers.llm.codex.chatgpt import CODEX_ENDPOINT_MODE
from aiuser.providers.llm.openai_compatible.client import (
    invalidate_openai_client,
    setup_openai_client,
)
from aiuser.providers.llm.openai_compatible.endpoints import (
    OPENAI_API_V1_URL,
    CompatEndpointKind,
    get_openai_compat_api_token_name,
    get_openai_compat_kind,
)
from aiuser.providers.llm.registry import list_llm_models
from aiuser.settings.utilities import (
    add_prompt_metrics_fields,
    confirm_pending,
)
from aiuser.types.abc import MixinMeta
from aiuser.utils.utilities import truncate_text

logger = logging.getLogger("red.bz_cogs.aiuser")


def _remove_codex_oauth(value):
    if isinstance(value, dict):
        value.pop("codex_oauth", None)
        for item in value.values():
            _remove_codex_oauth(item)
    elif isinstance(value, list):
        for item in value:
            _remove_codex_oauth(item)


BUILTIN_ENDPOINTS = {
    "openai": None,
    "openrouter": OPENROUTER_API_V1_URL,
    "ollama": "http://localhost:11434/v1/",
}


class MissingEndpointKey(Exception):
    pass


class ChatGPTActivationPhase(Enum):
    IDLE = auto()
    CHOOSING_ACCOUNT = auto()
    CHECKING_ACCOUNT = auto()
    SIGNING_IN = auto()
    APPLYING = auto()


class OwnerSettings(MixinMeta):
    @commands.group(aliases=["ai_userowner"])
    @checks.is_owner()
    @commands.bot_has_permissions(embed_links=True)
    async def aiuserowner(self, _):
        """For some settings that apply bot-wide."""

    @aiuserowner.group(
        name="default_model", aliases=["defaultmodel"], invoke_without_command=True
    )
    async def default_model(self, ctx: commands.Context):
        """Show the bot-wide default chat model.

        Servers use this default unless they have their own model set.

        - `aiuser model list`: List available models.
        - `aiuserowner default_model set <model>`: Set the bot-wide default.
        - `aiuserowner default_model clear`: Restore the built-in default.
        """
        model = await self.config.default_model()
        embed = discord.Embed(
            title="Default chat model:",
            description=model,
            color=await ctx.embed_color(),
        )
        embed.set_footer(text="Used by servers without their own model setting")
        return await ctx.send(embed=embed)

    @default_model.command(name="set")
    async def default_model_set(self, ctx: commands.Context, model: str):
        """Set the default chat model for servers without their own setting"""
        async with ctx.typing():
            models = await list_llm_models(self.services)
        if model not in models:
            await ctx.maybe_send_embed(":warning: Not a valid model!")
            return await self._paginate_models(ctx, models, query=model)

        await self.config.default_model.set(model)
        self.services.context_cache.clear()
        embed = discord.Embed(
            title="Default chat model is now set to:",
            description=model,
            color=await ctx.embed_color(),
        )
        embed.set_footer(text="Servers with their own model setting are unaffected")
        return await ctx.send(embed=embed)

    @default_model.command(name="clear", aliases=["reset"])
    async def default_model_clear(self, ctx: commands.Context):
        """Restore the built-in default chat model"""
        await self.config.default_model.clear()
        self.services.context_cache.clear()
        model = await self.config.default_model()
        embed = discord.Embed(
            title="Default chat model reset to:",
            description=model,
            color=await ctx.embed_color(),
        )
        return await ctx.send(embed=embed)

    @aiuserowner.group(name="decision", invoke_without_command=True)
    async def decision(self, ctx: commands.Context):
        """Show or configure the bot-wide decision model backend"""
        explicit_provider = await self.config.decision_provider()
        provider_name = await resolve_decision_provider_name(self.services)
        override_model = await self.config.decision_model()
        resolved = await resolve_decision_provider(self.services)
        embed = discord.Embed(
            title="Decision model settings",
            color=await ctx.embed_color(),
        )
        if explicit_provider:
            provider_text = f"`{explicit_provider}` (explicit)"
        elif provider_name:
            provider_text = f"`{provider_name}` (from chat endpoint)"
        else:
            provider_text = "`None` (set an explicit provider for this endpoint)"
        embed.add_field(name="Provider", value=provider_text, inline=False)

        if resolved is not None:
            _, model = resolved
            model_text = f"`{model}`"
            if not override_model:
                model_text += " (default)"
        elif override_model:
            model_text = f"`{override_model}` (API key missing)"
        elif provider_name:
            model_text = f"Missing `{provider_name}` API key"
        else:
            model_text = "`Unconfigured`"
        embed.add_field(name="Model", value=model_text, inline=False)
        return await ctx.send(embed=embed)

    @decision.group(name="provider", invoke_without_command=True)
    async def decision_provider(self, ctx: commands.Context):
        """Show the decision model provider"""
        explicit = await self.config.decision_provider()
        active = await resolve_decision_provider_name(self.services)
        if explicit:
            text = f"Decision provider: `{explicit}` (explicit override)"
        elif active:
            text = f"Decision provider: `{active}` (automatic from chat endpoint)"
        else:
            text = "Decision provider: `None` (current chat endpoint has no built-in Decisions API)"
        return await ctx.maybe_send_embed(text)

    @decision_provider.command(name="set")
    async def decision_provider_set(self, ctx: commands.Context, provider: str):
        """Set an explicit decision provider (`openrouter`, `openai`, `typesafe`, or `auto`)"""
        provider = provider.strip().lower()
        if provider in {"auto", "clear", "reset"}:
            previous = await resolve_decision_provider_name(self.services)
            await self.config.decision_provider.set(None)
            current = await resolve_decision_provider_name(self.services)
            if previous != current:
                await self.config.decision_model.set(None)
            if current:
                return await ctx.maybe_send_embed(
                    f"Decision provider reset to automatic (`{current}` from chat endpoint)."
                )
            return await ctx.maybe_send_embed(
                "Decision provider reset to automatic (unavailable on the current chat endpoint)."
            )

        if provider not in DECISION_PROVIDERS:
            choices = ", ".join(f"`{name}`" for name in DECISION_PROVIDERS)
            return await ctx.maybe_send_embed(
                f"Available decision providers: {choices}, or `auto`."
            )

        tokens = await self.bot.get_shared_api_tokens(provider)
        if not (isinstance(tokens, dict) and tokens.get("api_key")):
            return await ctx.maybe_send_embed(
                f"`{provider}` API key not set. Set it with "
                f"`{ctx.clean_prefix}set api {provider} api_key,VALUE`."
            )

        previous = await resolve_decision_provider_name(self.services)
        await self.config.decision_provider.set(provider)
        if previous != provider:
            await self.config.decision_model.set(None)
        default_model = DECISION_PROVIDERS[provider].default_model
        return await ctx.maybe_send_embed(
            f"Decision provider set to `{provider}` (model: `{default_model}`)."
        )

    @decision_provider.command(name="clear", aliases=["reset"])
    async def decision_provider_clear(self, ctx: commands.Context):
        """Follow the chat endpoint's own decision provider when available"""
        return await self.decision_provider_set(ctx, "auto")

    @decision.group(name="model", invoke_without_command=True)
    async def decision_model(self, ctx: commands.Context):
        """Show the bot-wide decision model used in decision reply mode"""
        override = await self.config.decision_model()
        resolved = await resolve_decision_provider(self.services)
        embed = discord.Embed(
            title="Decision model",
            color=await ctx.embed_color(),
        )
        if resolved is not None:
            provider, model = resolved
            embed.description = f"`{model}` (via `{provider.name}`)"
            if not override:
                embed.set_footer(text="Using the automatic default for this backend")
        elif override:
            embed.description = f"`{override}`"
            embed.set_footer(text="Decision provider is not currently available")
        else:
            embed.description = "Automatic (no decision provider currently available)"
        return await ctx.send(embed=embed)

    @decision_model.command(name="set")
    async def decision_model_set(self, ctx: commands.Context, *, model: str):
        """Override the decision model used in decision reply mode"""
        model = model.strip()
        if not model:
            return await ctx.maybe_send_embed("Provide a model name.")
        await self.config.decision_model.set(model)
        return await ctx.maybe_send_embed(f"Decision model set to `{model}`.")

    @decision_model.command(name="clear", aliases=["reset"])
    async def decision_model_clear(self, ctx: commands.Context):
        """Use the automatic default decision model for the active backend"""
        await self.config.decision_model.set(None)
        resolved = await resolve_decision_provider(self.services)
        if resolved is not None:
            provider, model = resolved
            return await ctx.maybe_send_embed(
                f"Decision model reset to automatic default: `{model}` (via `{provider.name}`)."
            )
        return await ctx.maybe_send_embed("Decision model reset to automatic default.")

    @aiuserowner.group(
        name="max_prompt_length",
        aliases=["maxpromptlength"],
        invoke_without_command=True,
    )
    async def max_prompt_length(self, ctx: commands.Context):
        """Show the maximum server prompt length"""
        length = await self.config.max_prompt_length()
        return await ctx.maybe_send_embed(
            f"Maximum prompt length: `{length}` characters"
        )

    @max_prompt_length.command(name="set")
    async def max_prompt_length_set(self, ctx: commands.Context, length: int):
        """Set the maximum server prompt length"""
        if length < 1:
            return await ctx.maybe_send_embed("Please enter a positive integer.")
        await self.config.max_prompt_length.set(length)
        return await ctx.maybe_send_embed(
            f"Maximum prompt length set to `{length}` characters."
        )

    @aiuserowner.group(
        name="max_topic_length", aliases=["maxtopiclength"], invoke_without_command=True
    )
    async def max_random_prompt_length(self, ctx: commands.Context):
        """Show the maximum random-message topic length"""
        length = await self.config.max_random_prompt_length()
        return await ctx.maybe_send_embed(
            f"Maximum topic length: `{length}` characters"
        )

    @max_random_prompt_length.command(name="set")
    async def max_random_prompt_length_set(self, ctx: commands.Context, length: int):
        """Set the maximum random-message topic length"""
        if length < 1:
            return await ctx.maybe_send_embed("Please enter a positive integer.")
        await self.config.max_random_prompt_length.set(length)
        return await ctx.maybe_send_embed(
            f"Maximum topic length set to `{length}` characters."
        )

    @aiuserowner.group(name="endpoint", invoke_without_command=True)
    async def endpoint(self, ctx: commands.Context):
        """Show the configured model endpoint"""
        url = await self.config.custom_openai_endpoint()
        display_url = "ChatGPT" if url == CODEX_ENDPOINT_MODE else (url or "OpenAI")
        return await ctx.maybe_send_embed(
            f"Model endpoint: `{truncate_text(display_url)}`"
        )

    @endpoint.command(name="set")
    async def endpoint_set(self, ctx: commands.Context, url: str):
        """Set an endpoint URL or a built-in endpoint name.

        Use `chatgpt` for a ChatGPT plan, `openrouter` or `ollama` for
        those providers, or `openai` for the API route.
        """
        return await self._set_custom_endpoint(ctx, url)

    @endpoint.command(name="clear")
    async def endpoint_clear(self, ctx: commands.Context):
        """Use the default OpenAI endpoint"""
        return await self._set_custom_endpoint(ctx, None)

    @aiuserowner.group(name="timeout", invoke_without_command=True)
    async def timeout(self, ctx: commands.Context):
        """Show the model endpoint request timeout"""
        seconds = await self.config.openai_endpoint_request_timeout()
        return await ctx.maybe_send_embed(
            f"Endpoint request timeout: `{seconds}` seconds"
        )

    @timeout.command(name="set")
    async def timeout_set(self, ctx: commands.Context, seconds: int):
        """Set the model endpoint request timeout"""
        if seconds < 1:
            return await ctx.maybe_send_embed(
                ":warning: Please enter a positive integer."
            )

        await self.config.openai_endpoint_request_timeout.set(seconds)
        await invalidate_openai_client(self.services)

        return await ctx.maybe_send_embed(
            f"Endpoint request timeout set to `{seconds}` seconds."
        )

    @aiuserowner.group(name="config")
    async def owner_config(self, _):
        """Import or export the complete cog configuration"""

    @owner_config.command(name="export")
    async def export_config(self, ctx: commands.Context):
        """Exports the current config to a json file

        :warning: JSON backend only
        """
        path = Path(cog_data_path(self) / "settings.json")

        if not path.exists():
            return await ctx.maybe_send_embed(
                ":warning: Export is only supported for json backends"
            )

        try:
            exported = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            logger.exception("Failed to read AIUser config for export")
            return await ctx.maybe_send_embed(
                ":warning: Failed to read the current config"
            )

        _remove_codex_oauth(exported)
        payload = BytesIO(json.dumps(exported, indent=4).encode("utf-8"))
        await ctx.send(file=discord.File(payload, filename="aiuser_config.json"))
        await ctx.tick()

    @owner_config.command(name="import")
    async def import_config(self, ctx: commands.Context):
        """Imports a config from json file (:warning: No checks are done)

         Make sure your new config is valid, and the old config is backed up.

        :warning: JSON backend only
        """
        if not ctx.message.attachments:
            return await ctx.maybe_send_embed(":warning: No file was attached.")

        file = ctx.message.attachments[0]
        try:
            new_config = json.loads(await file.read())
        except json.JSONDecodeError:
            return await ctx.maybe_send_embed(":warning: Invalid JSON format!")

        _remove_codex_oauth(new_config)

        path = Path(cog_data_path(self) / "settings.json")

        if not path.exists():
            return await ctx.maybe_send_embed(
                ":warning: Import is only supported for json backends"
            )

        embed = discord.Embed(
            title="Have you backed up your current config?",
            description=f":warning: This will overwrite the current config, and you will lose existing settings! \
                \n :warning: You may also break the cog or bot, if the config is invalid. \
                \n To fix, make sure you can access the config file: \n `{path}`",
            color=await ctx.embed_color(),
        )
        confirmed, confirm = await confirm_pending(ctx, embed)
        if not confirmed:
            return

        with path.open("w") as f:  # noqa: ASYNC230 - small local config export
            json.dump(new_config, f, indent=4)
        path.chmod(0o600)

        await self._refresh_cached_guild_options()

        return await confirm.edit(
            embed=discord.Embed(
                title="Overwritten!",
                description="You will need to restart the bot for the changes to take effect.",
                color=await ctx.embed_color(),
            )
        )

    async def _refresh_cached_guild_options(self):
        """Reload in-memory state derived from config."""
        await self.services.ignore_regex_cache.load_all()
        await self.services.consent.load()

    @aiuserowner.group(name="prompt", invoke_without_command=True)
    async def global_prompt(self, ctx: commands.Context):
        """Show the global default prompt"""
        prompt = await self.config.custom_text_prompt()
        embed = discord.Embed(
            title="Global default prompt",
            description=truncate_text(prompt) if prompt else "Built-in default",
            color=await ctx.embed_color(),
        )
        return await ctx.send(embed=embed)

    @global_prompt.command(name="set")
    async def global_prompt_set(
        self,
        ctx: commands.Context,
        *,
        prompt: Optional[str],  # noqa: UP045 - Red evaluates command converters on Python 3.9
    ):
        """Set the global default prompt from text or a text attachment"""
        if not prompt and ctx.message.attachments:
            if not ctx.message.attachments[0].filename.endswith(".txt"):
                return await ctx.maybe_send_embed(
                    ":warning: Invalid attachment. Must be a `.txt` file."
                )
            prompt = (await ctx.message.attachments[0].read()).decode("utf-8")

        if not prompt:
            return await ctx.maybe_send_embed(
                "Provide a prompt or attach a `.txt` file."
            )

        await self.config.custom_text_prompt.set(prompt)

        embed = discord.Embed(
            title="The global prompt is now changed to:",
            description=truncate_text(prompt),
            color=await ctx.embed_color(),
        )
        await add_prompt_metrics_fields(embed, self.services, ctx, prompt)
        return await ctx.send(embed=embed)

    @global_prompt.command(name="clear")
    async def global_prompt_clear(self, ctx: commands.Context):
        """Use the built-in global default prompt"""
        await self.config.custom_text_prompt.set(None)
        return await ctx.maybe_send_embed(
            "Global prompt reset to the built-in default."
        )

    async def _set_custom_endpoint(self, ctx: commands.Context, url: str | None):
        if self.endpoint_lock.locked():
            return await ctx.maybe_send_embed(
                "A provider change is already in progress."
            )
        async with self.endpoint_lock:
            if url in {"chatgpt", "codex", "codex-new"}:
                return await self._activate_codex_endpoint(
                    ctx, new_account=url == "codex-new"
                )
            if url in ("clear", "reset"):
                url = None
            url = BUILTIN_ENDPOINTS.get(url, url)
            await ctx.message.add_reaction("🔄")
            try:
                chat_model = await self._probe_endpoint(url)
            except (AuthenticationError, MissingEndpointKey):
                service = get_openai_compat_api_token_name(url)
                return await ctx.maybe_send_embed(
                    f":warning: Check the API key with `{ctx.clean_prefix}set api {service}`."
                )
            except Exception as exc:  # noqa: BLE001 - custom URLs can contain secrets
                logger.warning("Endpoint probe failed (%s)", type(exc).__name__)
                return await ctx.maybe_send_embed(
                    ":warning: Could not list models. Check the endpoint."
                )
            finally:
                await ctx.message.remove_reaction("🔄", ctx.me)
            image_model = chat_model
            restored_count, guilds_with_parameters = await self._apply_endpoint(
                url, chat_model
            )
        embed = await self._build_endpoint_update_embed(
            ctx=ctx,
            endpoint_url=url,
            chat_model=chat_model,
            image_model=image_model,
            restored_count=restored_count,
            guilds_with_parameters=guilds_with_parameters,
            include_third_party_footer=bool(url),
        )
        await ctx.send(embed=embed)

    async def _activate_codex_endpoint(
        self, ctx: commands.Context, new_account: bool = False
    ):
        if (
            getattr(self, "_chatgpt_activation_phase", ChatGPTActivationPhase.IDLE)
            is not ChatGPTActivationPhase.IDLE
        ):
            return await ctx.maybe_send_embed("ChatGPT setup is already in progress.")
        self._chatgpt_activation_phase = ChatGPTActivationPhase.CHOOSING_ACCOUNT
        try:
            return await self._run_codex_activation(ctx, new_account)
        finally:
            self._chatgpt_activation_phase = ChatGPTActivationPhase.IDLE

    async def _run_codex_activation(self, ctx: commands.Context, new_account: bool):
        from aiuser.providers.llm.codex.chatgpt import SignInPhase, finish, load, start
        from aiuser.providers.llm.codex.view import (
            AccountChoice,
            ChatGPTAccountView,
            ChatGPTLoginView,
        )

        saved = await load(self.bot)
        if saved.get("client_id") and not new_account:
            account_view = ChatGPTAccountView(self.bot, ctx.author.id)
            email = saved.get("email") or ""
            local, separator, domain = email.partition("@")
            account = (
                f"{local[:1]}•••@{domain}"
                if local and separator and domain
                else "a ChatGPT account"
            )
            account_message = await ctx.send(
                embed=discord.Embed(
                    title="Connect ChatGPT",
                    description=f"Connected as **{discord.utils.escape_markdown(account)}**. Choose an account to use.",
                    color=await ctx.embed_color(),
                ),
                view=account_view,
            )
            timed_out = await account_view.wait()
            if timed_out or account_view.choice in (
                AccountChoice.WAITING,
                AccountChoice.EXPIRED,
            ):
                for item in account_view.children:
                    item.disabled = True
                try:
                    await account_message.edit(
                        content="ChatGPT sign-in timed out.",
                        view=account_view,
                    )
                except discord.HTTPException:
                    pass
                return
            try:
                await account_message.edit(view=None)
            except discord.HTTPException:
                pass
            new_account = account_view.choice is AccountChoice.SWITCH

        self._chatgpt_activation_phase = ChatGPTActivationPhase.CHECKING_ACCOUNT
        models = None
        if not new_account:
            try:
                models = (
                    await list_llm_models(self.services)
                    if await self.config.custom_openai_endpoint() == CODEX_ENDPOINT_MODE
                    else None
                )
                if models is None:
                    from aiuser.providers.llm.codex.provider import CodexProvider

                    models = await CodexProvider(self.config, self.bot).list_models()
            except Exception as exc:  # noqa: BLE001 - do not expose authentication errors
                logger.info("Saved ChatGPT login unavailable (%s)", type(exc).__name__)
        if not models:
            self._chatgpt_activation_phase = ChatGPTActivationPhase.SIGNING_IN
            url, pending = await start(self.bot, new_account=new_account)
            view = ChatGPTLoginView(self.bot, ctx.author.id)
            message = await ctx.send(
                embed=discord.Embed(
                    title="Sign in with ChatGPT",
                    description=(
                        f"[Open ChatGPT sign-in]({url})\n\n"
                        "After signing in, copy the full URL from your browser's address bar "
                        "and select **Paste callback URL** below. "
                        "Your browser may say it cannot connect - that's expected."
                    ),
                    color=await ctx.embed_color(),
                ).set_footer(
                    text="Paste the URL only into the private form, never in a channel."
                ),
                view=view,
            )
            try:
                await view.wait()
                if view.result.cancelled() or not view.result.done():
                    pending.phase = SignInPhase.EXPIRED
                    for item in view.children:
                        item.disabled = True
                    try:
                        await message.edit(
                            content="ChatGPT sign-in timed out.",
                            embed=None,
                            view=view,
                        )
                    except discord.HTTPException:
                        pass
                    return
                callback, interaction = view.result.result()
                try:
                    models = await finish(self.bot, pending, callback)
                except Exception as exc:  # noqa: BLE001 - callbacks can contain secrets
                    logger.warning("ChatGPT sign-in failed (%s)", type(exc).__name__)
                    await interaction.followup.send(
                        "ChatGPT sign-in failed. Start again and check the bot logs for the error type.",
                        ephemeral=True,
                    )
                    return await message.edit(
                        content="ChatGPT sign-in failed.", embed=None, view=None
                    )
                await interaction.followup.send(
                    "ChatGPT sign-in succeeded.", ephemeral=True
                )
                await message.edit(
                    content="ChatGPT sign-in completed.", embed=None, view=None
                )
            finally:
                if pending.phase is SignInPhase.WAITING:
                    pending.phase = SignInPhase.CANCELLED
                view.stop()
        self._chatgpt_activation_phase = ChatGPTActivationPhase.APPLYING
        selected_model = models[0]
        restored_count, guilds_with_parameters = await self._apply_endpoint(
            CODEX_ENDPOINT_MODE, selected_model, models
        )

        complete = await self._build_endpoint_update_embed(
            ctx=ctx,
            endpoint_url=CODEX_ENDPOINT_MODE,
            chat_model=selected_model,
            image_model=selected_model,
            restored_count=restored_count,
            guilds_with_parameters=guilds_with_parameters,
        )
        await ctx.send(embed=complete)

    async def _probe_endpoint(self, url: str | None) -> str:
        # Pass an explicit base URL even for OpenAI, or the client uses the active endpoint.
        client = await setup_openai_client(
            self.bot, self.config, OPENAI_API_V1_URL if url is None else url
        )
        if client is None:
            raise MissingEndpointKey
        kind = get_openai_compat_kind(url)
        async with client:
            if kind is CompatEndpointKind.OPENROUTER:
                # OpenRouter's public model list also works with a revoked key.
                await client.get(f"{OPENROUTER_API_V1_URL}key", cast_to=dict)
            models = await client.models.list()
        if kind is CompatEndpointKind.OPENROUTER:
            return f"openai/{DEFAULT_LLM_MODEL}"
        if kind is CompatEndpointKind.OPENAI:
            return DEFAULT_LLM_MODEL
        return models.data[0].id

    async def _apply_endpoint(
        self, url: str | None, selected_model: str, models: list[str] | None = None
    ):
        async with self.settings_lock:
            previous_url = await self.config.custom_openai_endpoint()
            await self._save_current_endpoint_models(previous_url)
            if models is not None:
                await self._filter_chatgpt_history(models, selected_model)
            await invalidate_openai_client(self.services)
            try:
                await self.config.custom_openai_endpoint.set(url)
                result = await self._restore_endpoint_models(
                    url, selected_model, selected_model
                )
            except Exception:
                await self.config.custom_openai_endpoint.set(previous_url)
                await invalidate_openai_client(self.services)
                await self._restore_endpoint_models(
                    previous_url, selected_model, selected_model
                )
                raise
            if previous_url != url:
                self.services.context_cache.clear()
            return result

    async def _filter_chatgpt_history(self, models, selected_model):
        history = await self.config.endpoint_model_history()
        saved_models = history.get(self._endpoint_history_key(CODEX_ENDPOINT_MODE), {})
        if saved_models.get("__default_model__") not in models:
            saved_models.pop("__default_model__", None)
        for key, value in list(saved_models.items()):
            if key == "__default_model__":
                continue
            if value.get("chat_model") and value["chat_model"] not in models:
                value["chat_model"] = None
            if value.get("image_model") and value["image_model"] not in models:
                value["image_model"] = selected_model
        await self.config.endpoint_model_history.set(history)

    async def _build_endpoint_update_embed(
        self,
        ctx: commands.Context,
        endpoint_url: str | None,
        chat_model: str,
        image_model: str,
        restored_count: int,
        guilds_with_parameters: list[str],
        *,
        include_third_party_footer: bool = False,
    ) -> discord.Embed:
        embed = discord.Embed(
            title="Bot Custom OpenAI endpoint",
            color=await ctx.embed_color(),
        )
        if restored_count > 0:
            total_guilds = len(await self.config.all_guilds())
            value = (
                "Restored previously set models on this endpoint for "
                f"{restored_count} servers."
            )
            if restored_count < total_guilds:
                value += (
                    f"\nA further {total_guilds - restored_count} servers will use "
                    f"the default `{chat_model}` for chat and `{image_model}` for "
                    "scanning images."
                )
            embed.add_field(
                name="🔄 Restored",
                value=value,
                inline=False,
            )
        else:
            embed.add_field(
                name="🔄 Reset",
                value=(
                    "Servers without their own model setting will use the default "
                    f"`{chat_model}` for chat. All servers were set to `{image_model}` "
                    "for scanning images."
                ),
                inline=False,
            )

        if guilds_with_parameters:
            embed.add_field(
                name=":warning: Caution",
                value=f"Custom parameters have been set in the following servers: `{', '.join(guilds_with_parameters)}`\nThey may not work with the new endpoint!",
                inline=False,
            )

        if endpoint_url:
            if endpoint_url == CODEX_ENDPOINT_MODE:
                embed.description = "Endpoint set to ChatGPT plan access."
            else:
                embed.description = f"Endpoint set to {endpoint_url}."
            if include_third_party_footer:
                embed.set_footer(
                    text="❗ Third party models may have undesirable results with this cog."
                )
        else:
            embed.description = "Endpoint reset back to official OpenAI endpoint."
        return embed

    def _endpoint_history_key(self, endpoint_url: str | None) -> str:
        if endpoint_url == CODEX_ENDPOINT_MODE:
            return CODEX_ENDPOINT_MODE
        if not endpoint_url:
            return "default"
        return endpoint_url or "default"

    async def _save_current_endpoint_models(self, endpoint_url: str | None):
        history = await self.config.endpoint_model_history()
        key = self._endpoint_history_key(endpoint_url)
        history[key] = {"__default_model__": await self.config.default_model()}
        for guild_id in await self.config.all_guilds():
            guild_config = self.config.guild_from_id(guild_id)
            history[key][str(guild_id)] = {
                "chat_model": await guild_config.model(default=None),
                "image_model": await guild_config.scan_images_model(),
            }
        await self.config.endpoint_model_history.set(history)

    async def _restore_endpoint_models(
        self,
        endpoint_url: str | None,
        chat_model: str,
        image_model: str,
    ) -> tuple[int, list[str]]:
        history = await self.config.endpoint_model_history()
        saved_models = history.get(self._endpoint_history_key(endpoint_url), {})
        chat_model = saved_models.get("__default_model__", chat_model)
        await self.config.default_model.set(chat_model)

        restored_count = 0
        guilds_with_parameters = []
        for guild_id in await self.config.all_guilds():
            guild_config = self.config.guild_from_id(guild_id)
            if str(guild_id) in saved_models:
                saved_chat_model = saved_models[str(guild_id)]["chat_model"]
                if saved_chat_model is None:
                    await guild_config.model.clear()
                else:
                    await guild_config.model.set(saved_chat_model)
                await guild_config.scan_images_model.set(
                    saved_models[str(guild_id)]["image_model"]
                )
                restored_count += 1
            else:
                await guild_config.model.clear()
                await guild_config.scan_images_model.set(image_model)

            if await guild_config.parameters():
                guild = self.bot.get_guild(guild_id)
                if guild:
                    guilds_with_parameters.append(str(guild.name))

        return restored_count, guilds_with_parameters
