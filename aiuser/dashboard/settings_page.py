from __future__ import annotations

import asyncio
import hashlib
import itertools
import json
import logging
import pathlib
import re
from collections import Counter
from dataclasses import replace

import discord
import httpx
import tiktoken
from openai import AuthenticationError

from aiuser.config.model_info import get_model_info
from aiuser.dashboard.decorator import dashboard_page
from aiuser.dashboard.links import SERVER_SETTINGS_PAGE
from aiuser.dashboard.settings.changes import (
    MAX_OPTIN_MEMBERS,
    Change,
    ChangePlan,
    ChangePlanner,
    ChangesError,
    list_models,
    parse_changes,
    save_changes,
)
from aiuser.dashboard.settings.keys import chat_provider_status, missing_keys
from aiuser.dashboard.settings.permissions import (
    can_change,
    command_access,
    visible,
    write_only_prompt,
)
from aiuser.dashboard.settings.schema import (
    ADMIN,
    FIELDS,
    GUILD,
    MANAGER,
    OWNER,
    find_field,
)
from aiuser.dashboard.settings.snapshot import build_snapshot, member_role_ids
from aiuser.providers.llm.codex.chatgpt import CODEX_ENDPOINT_MODE
from aiuser.providers.llm.codex.provider import CodexProvider
from aiuser.providers.llm.openai_compatible.endpoints import (
    CompatEndpointKind,
    get_openai_compat_kind,
)
from aiuser.settings.owner import BUILTIN_ENDPOINTS, MissingEndpointKey
from aiuser.types.abc import MixinMeta
from aiuser.utils.prompt_metrics import get_prompt_metrics
from aiuser.utils.utilities import get_word_tokens

logger = logging.getLogger("red.bz_cogs.aiuser")

SETTINGS_PAGE_PATH = pathlib.Path(__file__).parent / "settings" / "page.html"
TEMPLATES_PATH = pathlib.Path(__file__).parent / "templates"
MAX_FOUND_MEMBERS = 10
MAX_COUNTED_CHARACTERS = 100_000
PAGE_PARTS = {
    "editor_styles": r"<style>(.*?)</style>",
    "editor_markup": r"</style>(.*?)<script>",
    "editor_script": r"<script>(.*?)</script>",
}


def _editor_parts() -> dict[str, str]:
    """Split the settings page into the parts that the template needs."""
    page = SETTINGS_PAGE_PATH.read_text(encoding="utf-8")
    return {
        name: re.search(pattern, page, re.DOTALL)[1]
        for name, pattern in PAGE_PARTS.items()
    }


async def _get_access(
    cog: MixinMeta, guild: discord.Guild | None, user: discord.User
) -> frozenset[str]:
    """Return what *user* may use, like the checks on the commands do."""
    if await cog.bot.is_owner(user):
        return frozenset((OWNER, ADMIN, MANAGER))
    member = guild.get_member(user.id) if guild else None
    if member is None:
        return frozenset()
    return await command_access(cog, member)


async def _missing_keys(
    cog: MixinMeta, guild: discord.Guild | None, access: frozenset[str]
) -> dict:
    # Only the owner has settings that need a key
    if OWNER not in access:
        return {}
    return await missing_keys(cog.bot, await _prefix(cog, guild))


async def _chat_model(cog: MixinMeta, guild: discord.Guild | None) -> str:
    model = await cog.config.guild(guild).model() if guild else None
    return model or await cog.config.default_model()


async def _count_tokens(
    cog: MixinMeta, guild: discord.Guild | None, text: str, *, show_prompt: bool
) -> dict[str, str | None]:
    """Estimate the tokens and cost of a prompt, like the commands show them."""
    text = text[:MAX_COUNTED_CHARACTERS]
    if guild:
        # These can be long. The others are close enough as they are written.
        server_prompt = (
            (await cog.config.guild(guild).custom_text_prompt() or "")
            if show_prompt
            else ""
        )
        emojis = " ".join(str(emoji) for emoji in guild.emojis)
        for name, value in (
            ("{serverprompt}", server_prompt),
            ("{serveremojis}", emojis),
        ):
            # No more often than fits in what is counted
            fits = MAX_COUNTED_CHARACTERS // max(len(value), 1) + 1
            text = text.replace(name, value, fits)
    metrics = await get_prompt_metrics(
        text[:MAX_COUNTED_CHARACTERS], await _chat_model(cog, guild)
    )
    return {"tokens": metrics.token_label, "cost": metrics.cost_per_1k_label}


async def _weight_encoding(
    cog: MixinMeta, guild: discord.Guild | None
) -> tiktoken.Encoding | None:
    if guild is None:
        return None
    model = await _chat_model(cog, guild)
    try:
        # The first use of an encoding downloads it
        return await asyncio.to_thread(tiktoken.encoding_for_model, model)
    except KeyError:
        return None
    except Exception:
        logger.exception("Could not load the tokenizer for the settings page")
        return None


async def _weights_work(cog: MixinMeta, guild: discord.Guild | None) -> bool:
    """Return whether the bot sends word weights, which some models and APIs refuse."""
    endpoint = await cog.config.custom_openai_endpoint()
    if (
        endpoint == CODEX_ENDPOINT_MODE
        or get_openai_compat_kind(endpoint) is CompatEndpointKind.OPENAI
    ):
        return False
    return get_model_info(await _chat_model(cog, guild)).supports_logit_bias


async def _weight_words(
    cog: MixinMeta, guild: discord.Guild | None
) -> dict[str, str] | None:
    """Return the word of each token that has a weight, or None without a tokenizer."""
    encoding = await _weight_encoding(cog, guild)
    if encoding is None:
        return None
    words = {}
    weights = await cog.config.guild(guild).weights()
    for token in find_field(GUILD, "weights").to_page(weights) or ():
        try:
            words[token] = encoding.decode([int(token)]).strip().lower() or f"#{token}"
        except (KeyError, ValueError, OverflowError):
            words[token] = f"#{token}"
    return words


async def _find_word(cog: MixinMeta, guild: discord.Guild, word: str) -> dict:
    """Return the tokens that a weight for *word* applies to."""
    encoding = await _weight_encoding(cog, guild)
    if encoding is None:
        return {"tokens": []}
    tokens = encoding.encode(word, disallowed_special=())
    if len(tokens) != 1:
        return {"tokens": [], "pieces": [encoding.decode([token]) for token in tokens]}
    return {"tokens": [str(token) for token in get_word_tokens(word, encoding)]}


async def _snapshot(
    cog: MixinMeta,
    guild: discord.Guild | None,
    access: frozenset[str],
    viewer: discord.Member | None,
    *,
    with_models: bool,
) -> dict:
    models = []
    if with_models and OWNER in access:
        try:
            models = await list_models(cog)
        except Exception:
            logger.exception("Could not list models for the settings page")
    keys = await _missing_keys(cog, guild, access)
    words = (
        await _weight_words(cog, guild)
        if visible(find_field(GUILD, "weights"), access)
        else None
    )
    snapshot = await build_snapshot(
        cog.config, guild, models, keys, access, words, viewer
    )
    if guild is None and OWNER in access:
        snapshot["chat_provider"] = await chat_provider_status(
            cog.bot, await cog.config.custom_openai_endpoint()
        )
    return {**snapshot, "weights_work": await _weights_work(cog, guild)}


async def _hide_unavailable(
    cog: MixinMeta, guild: discord.Guild | None, snapshot: dict
) -> None:
    """Leave out settings that *guild* cannot use, unless they are set already."""
    if guild is None:
        return
    values = snapshot["values"][GUILD]
    hidden = set()
    if values.get("optin_by_default") is False:
        count = await cog._get_guild_member_count(guild)
        if count is not None and count > MAX_OPTIN_MEMBERS:
            hidden.add("optin_by_default")
    # The owner can choose another chat model on the page, so they keep this one
    if (
        not snapshot["is_owner"]
        and (snapshot["weight_words"] is None or not snapshot["weights_work"])
        and not values.get("weights")
    ):
        hidden.add("weights")
    fields = [field for field in snapshot["fields"] if field["key"] not in hidden]
    used = {field["section"] for field in fields}
    if snapshot["write_only_prompt"]:
        used.add("prompts")
    snapshot["fields"] = fields
    snapshot["sections"] = [item for item in snapshot["sections"] if item["id"] in used]


def _fingerprint(plan: ChangePlan) -> str:
    """Identify what the owner reviewed, so nothing else can be saved."""
    changes = [
        (
            c.scope,
            c.target_id,
            c.field.key,
            c.old_raw,
            c.new_raw,
        )
        for c in plan.changes
    ]
    return hashlib.sha256(json.dumps(changes, sort_keys=True).encode()).hexdigest()


def _describe_problem(problem: str) -> dict:
    scope, target_id, key = getattr(problem, "setting", None) or (None, 0, None)
    return {
        "text": problem,
        "message": getattr(problem, "message", ""),  # without the setting's name
        "scope": scope,
        "id": str(target_id),
        "key": key,
    }


async def _prefix(cog: MixinMeta, guild: discord.Guild | None) -> str:
    """Return the first prefix that is not a mention of the bot."""
    prefixes = await cog.bot.get_valid_prefixes(guild)
    return next((p for p in prefixes if not p.startswith("<@")), prefixes[0])


def _describe(plan: ChangePlan) -> dict:
    return {
        "fingerprint": _fingerprint(plan),
        "warnings": plan.warnings,
        "changes": [
            {
                "scope": change.scope,
                "id": str(change.target_id),
                "key": change.field.key,
                "current": change.field.to_page(
                    change.old_raw, override=change.is_override
                ),
                "outdated": change.outdated,
                "automatic": change.automatic,
            }
            for change in plan.changes
        ],
    }


def _find_members(guild: discord.Guild, query: str) -> list[dict]:
    query = query.strip().lower()
    found = (
        member
        for member in guild.members
        if query == str(member.id)
        or query in member.display_name.lower()
        or query in member.name.lower()
    )
    found = list(itertools.islice(found, MAX_FOUND_MEMBERS))
    names = Counter(member.display_name for member in found)
    return [
        {
            "id": str(member.id),
            "roles": member_role_ids(member),
            "name": member.display_name
            if names[member.display_name] == 1
            else f"{member.display_name} (@{member.name})",
        }
        for member in found
    ]


async def _handle_changes(
    cog: MixinMeta,
    guild: discord.Guild | None,
    form,
    access: frozenset[str],
    viewer: discord.Member | None,
) -> dict:
    """Review the posted changes, and save them if they match the last review."""
    prefix = await _prefix(cog, guild)
    try:
        raw_changes = parse_changes(form.get("changes", ""))
        plan = await ChangePlanner(cog, prefix, guild, access, viewer).build(
            raw_changes
        )
        if form.get("action") != "save" or form.get("fingerprint") != _fingerprint(
            plan
        ):
            return _describe(plan)
        try:
            await save_changes(cog, guild, plan, discord.utils.utcnow())
        except ChangesError:
            # Changed since the plan was built, so show the review again
            planner = ChangePlanner(cog, prefix, guild, access, viewer)
            return _describe(await planner.build(raw_changes))
    except ChangesError as error:
        return {"problems": [_describe_problem(problem) for problem in error.problems]}
    return {
        "can_undo": all(
            can_change(replace(c, old_raw=c.new_raw, new_raw=c.old_raw), access)
            for c in plan.changes
        ),
        "snapshot": await _snapshot(cog, guild, access, viewer, with_models=False),
    }


async def _switch_provider(cog: MixinMeta, form: dict) -> dict:
    target = form.get("target")
    if target not in (*BUILTIN_ENDPOINTS, "chatgpt", "custom"):
        return {"error": "Choose a provider."}
    if cog.endpoint_lock.locked():
        return {
            "error": "Another provider change is in progress. Reload the page and try again."
        }
    async with cog.endpoint_lock:
        previous = await cog.config.custom_openai_endpoint()
        current = await chat_provider_status(cog.bot, previous)
        if (
            current["id"] != form.get("previous")
            or current.get("host", "") != form.get("previous_host", "")
            or (current["id"] == target and target != "custom")
        ):
            return {"error": "The provider changed. Reload the page before switching."}
        if target == "custom":
            raw = form.get("url", "").strip()
            try:
                parsed = httpx.URL(raw)
            except (httpx.InvalidURL, ValueError):
                return {"error": "Enter a valid endpoint URL."}
            if (
                not parsed.host
                or parsed.userinfo
                or any(c in raw for c in "?#\\")
                or any(c.isspace() for c in raw)
                or not (
                    parsed.scheme == "https"
                    or (
                        parsed.scheme == "http"
                        and parsed.host in {"localhost", "127.0.0.1", "::1"}
                    )
                )
            ):
                return {
                    "error": "Use HTTPS or local HTTP without credentials, a query, or a fragment."
                }
            url = str(parsed)
            if url == previous:
                return {"error": "This endpoint is already active."}
        else:
            url = (
                CODEX_ENDPOINT_MODE
                if target == "chatgpt"
                else BUILTIN_ENDPOINTS[target]
            )
        candidate = await chat_provider_status(cog.bot, url)
        prefix = await _prefix(cog, None)
        models = None
        try:
            if target == "chatgpt":
                if not candidate["signed_in"]:
                    raise MissingEndpointKey
                models = await asyncio.wait_for(
                    CodexProvider(cog.config, cog.bot).list_models(), 15
                )
                selected = models[0]
            else:
                selected = await asyncio.wait_for(cog._probe_endpoint(url), 15)
        except Exception as exc:  # noqa: BLE001 - provider errors can contain credentials
            if target == "chatgpt":
                return {
                    "error": f"The bot could not load ChatGPT models. Check your sign-in in Discord with `{prefix}aiuserowner endpoint set chatgpt`."
                }
            if isinstance(exc, (AuthenticationError, MissingEndpointKey)):
                service = candidate["service"]
                provider_name = {"openrouter": "OpenRouter", "openai": "OpenAI"}.get(
                    service
                )
                if isinstance(exc, MissingEndpointKey):
                    reason = (
                        f"The bot has no API key for {provider_name}."
                        if provider_name
                        else "The bot has no API key for this endpoint."
                    )
                else:
                    actor = provider_name or (
                        "Ollama" if target == "ollama" else "The endpoint"
                    )
                    reason = f"{actor} rejected the API key."
                if target == "custom":
                    action = (
                        "Set an API key in Discord with the command above."
                        if isinstance(exc, MissingEndpointKey)
                        else "Set a valid API key in Discord with the command above."
                    )
                    return {"error": f"{reason} The provider did not change. {action}"}
                return {
                    "error": f"{reason} The provider did not change. Run `{prefix}set api {service}` in Discord, click the button, and enter `api_key <value>` in the private form."
                }
            if target == "custom":
                return {
                    "error": "The bot could not load models. Check the endpoint URL and try again."
                }
            return {
                "error": "The bot could not load models. Check that the provider is reachable and has models available."
            }
        try:
            _, warnings = await cog._apply_endpoint(url, selected, models)
        except Exception as exc:  # noqa: BLE001 - do not expose config values
            logger.error("Provider change failed (%s)", type(exc).__name__)
            return {
                "error": "The bot could not finish switching providers. Reload the page to check the current settings."
            }
        return {"switched": True, "parameters": len(warnings)}


async def _serve(
    self: MixinMeta, guild: discord.Guild | None, user: discord.User, kwargs: dict
) -> dict:
    """Show or save the settings of *guild*, or the bot-wide ones without a guild."""
    if self.services is None:
        return {
            "status": 1,
            "error_title": "AIUser is still loading. Try again shortly.",
        }

    # Recompute permissions on every request, including review, save and Undo.
    access = await _get_access(self, guild, user)
    if not access or (
        guild
        and not write_only_prompt(access)
        and not any(visible(field, access) for field in FIELDS if field.scope == GUILD)
    ):
        # Red renders page errors as HTML, but the editor expects JSON.
        if kwargs["method"] == "POST":
            return {"status": 0, "data": {"forbidden": True}}
        return {
            "status": 1,
            "message": "Forbidden access.",
            "error_code": 403,
            "error_message": "You do not have access to these settings. Check your Red command permissions.",
        }

    # Admins only get the channels that they can see in Discord
    viewer = None if OWNER in access else guild.get_member(user.id)

    # Every reply carries a new token because they expire after an hour
    csrf = kwargs["csrf_token"][1]
    if kwargs["method"] == "POST":
        if not kwargs["Form"]().validate():
            return {"status": 0, "data": {"expired": True, "csrf": csrf}}
        form = kwargs["data"]["form"]
        if form.get("action") == "switch_provider":
            if guild is not None or OWNER not in access:
                return {"status": 0, "data": {"forbidden": True}}
            result = await _switch_provider(self, form)
            return {"status": 0, "data": {**result, "csrf": csrf}}
        if guild and form.get("action") == "replace_prompt":
            text = form.get("text", "")
            if (
                not write_only_prompt(access)
                or not isinstance(text, str)
                or not text.strip()
                or len(text) > await self.config.max_prompt_length()
            ):
                return {
                    "status": 0,
                    "data": {
                        "error": "Check your permissions and prompt length.",
                        "csrf": csrf,
                    },
                }
            old = await self.config.guild(guild).custom_text_prompt()
            change = Change(
                find_field(GUILD, "custom_text_prompt"),
                GUILD,
                guild.id,
                "Server",
                old,
                text,
            )
            try:
                await save_changes(
                    self, guild, ChangePlan([change]), discord.utils.utcnow()
                )
            except ChangesError:
                return {
                    "status": 0,
                    "data": {"error": "The prompt changed. Try again.", "csrf": csrf},
                }
            return {"status": 0, "data": {"saved": True, "csrf": csrf}}
        if guild and form.get("action") == "members":
            if not any(
                visible(field, access, "member")
                for field in FIELDS
                if "member" in field.overrides or field.key == "members_whitelist"
            ):
                return {"status": 0, "data": {"members": [], "csrf": csrf}}
            members = _find_members(guild, form.get("query", ""))
            return {"status": 0, "data": {"members": members, "csrf": csrf}}
        if form.get("action") == "count":
            text = form.get("text", "")
            show_prompt = visible(find_field(GUILD, "custom_text_prompt"), access)
            if (
                guild
                and not show_prompt
                and not visible(find_field(GUILD, "random_messages_prompts"), access)
            ):
                return {"status": 0, "data": {"csrf": csrf}}
            count = await _count_tokens(self, guild, text, show_prompt=show_prompt)
            return {"status": 0, "data": {**count, "csrf": csrf}}
        if (
            guild
            and form.get("action") == "word"
            and visible(find_field(GUILD, "weights"), access)
        ):
            found = await _find_word(self, guild, form.get("word", "")[:100])
            return {"status": 0, "data": {**found, "csrf": csrf}}
        try:
            result = await _handle_changes(self, guild, form, access, viewer)
        except Exception:
            logger.exception("Could not handle changes from the dashboard")
            result = {
                "problems": [
                    _describe_problem(
                        "The bot could not process these changes. Check the bot logs "
                        "for details."
                    )
                ]
            }
        if "snapshot" not in result:
            # A key may have been added in Discord while the page was open
            result["missing_keys"] = await _missing_keys(self, guild, access)
        return {"status": 0, "data": {**result, "csrf": csrf}}

    snapshot = await _snapshot(self, guild, access, viewer, with_models=True)
    await _hide_unavailable(self, guild, snapshot)
    if not snapshot["sections"] or (
        snapshot["random_messages_off"]
        and all(section["id"] == "random" for section in snapshot["sections"])
    ):
        return {
            "status": 1,
            "error_code": 403,
            "message": "No available settings",
            "error_message": "No settings are currently available to you.",
        }
    return {
        "status": 0,
        "web_content": {
            "source": (TEMPLATES_PATH / "settings_page.html").read_text(
                encoding="utf-8"
            ),
            "expanded": True,
            "editor_data": {
                "snapshot": snapshot,
                "csrf": csrf,
                "prefix": await _prefix(self, guild),
            },
            **_editor_parts(),
        },
    }


@dashboard_page(
    name=SERVER_SETTINGS_PAGE,
    description="Choose a server to manage replies, prompts, tools, and overrides.",
    methods=("GET", "POST"),
)
async def settings_page(
    self: MixinMeta, guild: discord.Guild, user: discord.User, **kwargs
):
    return await _serve(self, guild, user, kwargs)


@dashboard_page(
    name="bot_defaults",
    description="Set default models, providers, and admin limits across all servers.",
    methods=("GET", "POST"),
    is_owner=True,
)
async def bot_settings_page(self: MixinMeta, user: discord.User, **kwargs):
    return await _serve(self, None, user, kwargs)


# Keep existing bookmarks working without duplicate entries in Third Parties.
@dashboard_page(name="settings", methods=("GET", "POST"), hidden=True)
async def legacy_settings_page(
    self: MixinMeta, guild: discord.Guild, user: discord.User, **kwargs
):
    return await settings_page(self, guild, user, **kwargs)


@dashboard_page(
    name="bot_settings", methods=("GET", "POST"), is_owner=True, hidden=True
)
async def legacy_bot_settings_page(self: MixinMeta, user: discord.User, **kwargs):
    return await bot_settings_page(self, user, **kwargs)


@dashboard_page(
    name="bot_defaults_and_limits", methods=("GET", "POST"), is_owner=True, hidden=True
)
async def legacy_bot_defaults_page(self: MixinMeta, user: discord.User, **kwargs):
    return await bot_settings_page(self, user, **kwargs)
