"""Validates and saves the changes made on the settings page.

The browser is untrusted: every value is checked again here, under the same rules
as the matching commands. Nothing is saved if any change is invalid.
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime
from itertools import chain
from typing import TYPE_CHECKING, Any

import discord

from aiuser.config.defaults import DEFAULT_GUILD, DEFAULT_STT_PROVIDER
from aiuser.config.model_info import get_model_info
from aiuser.dashboard.settings.keys import missing_key_message
from aiuser.dashboard.settings.permissions import can_change, visible
from aiuser.dashboard.settings.schema import (
    CHANNEL,
    GLOBAL,
    GUILD,
    LENGTH_LIMITS,
    MEMBER,
    OWNER,
    ROLE,
    Field,
    InvalidValueError,
    find_field,
    load_object,
)
from aiuser.dashboard.settings.snapshot import (
    config_group,
    is_visible,
)
from aiuser.functions import names
from aiuser.functions.scrape.providers import FIRECRAWL
from aiuser.functions.scrape.providers import NATIVE as SCRAPE_NATIVE
from aiuser.functions.search.providers import NATIVE as SEARCH_NATIVE
from aiuser.functions.search.providers import PROVIDER_KEY_SERVICES, SEARXNG
from aiuser.providers.decision import get_decision_provider_name
from aiuser.providers.llm.codex.chatgpt import CODEX_ENDPOINT_MODE
from aiuser.providers.llm.openai_compatible.client import invalidate_openai_client
from aiuser.providers.llm.openai_compatible.endpoints import (
    CompatEndpointKind,
    get_openai_compat_kind,
    is_openrouter_endpoint,
)
from aiuser.providers.llm.registry import list_llm_models
from aiuser.providers.speech.stt import DEFAULT_MODELS as STT_DEFAULT_MODELS
from aiuser.providers.speech.tts import DEFAULT_MODELS as TTS_DEFAULT_MODELS
from aiuser.providers.speech.tts import DEFAULT_VOICES as TTS_DEFAULT_VOICES
from aiuser.types.enums import ReplyMode

if TYPE_CHECKING:
    from aiuser.types.abc import MixinMeta

logger = logging.getLogger("red.bz_cogs.aiuser")

MAX_CHANGES = 2000
MAX_UNKNOWN_MEMBERS = 5
MODEL_LIST_TIMEOUT = 10
MAX_REPLACED = 50
# (server, *setting) -> what the last saves replaced, so that they can be undone even if
# the value would be refused now. Text is saved several times while it is typed.
_replaced: dict[tuple, deque] = {}
# Saves check the old values first, so nothing else may be saved in between
_save_lock = asyncio.Lock()
_mcp_tasks: set[asyncio.Task] = set()
MAX_OPTIN_MEMBERS = 150
CHANCE_KEYS = (
    "reply_percent",
    "conversation_reply_percent",
    "conversation_reply_time",
)


class Problem(str):
    """A problem to show the user, and the setting it is about if there is one."""

    setting: tuple[str, int, str] | None = None
    message: str = ""

    @classmethod
    def about(cls, setting: tuple[str, int, str], label: str, message: str) -> Problem:
        problem = cls(f"{label}: {message}")
        problem.setting = setting
        problem.message = message
        return problem


class ChangesError(Exception):
    """The changes cannot be saved. ``problems`` is shown to the user."""

    def __init__(self, *problems: str):
        super().__init__("\n".join(problems))
        self.problems = list(problems)


@dataclass
class Change:
    field: Field
    scope: str
    target_id: int
    target_name: str
    old_raw: Any
    new_raw: Any
    # The setting was edited elsewhere after the page was opened
    outdated: bool = False
    # Made by the bot because of another change, not by the page
    automatic: bool = False

    @property
    def is_override(self) -> bool:
        return self.scope not in (GLOBAL, GUILD)

    @property
    def setting(self) -> tuple[str, int, str]:
        return self.scope, self.target_id, self.field.key

    @property
    def label(self) -> str:
        return f"{self.target_name} - {self.field.label}"


@dataclass
class ChangePlan:
    changes: list[Change] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    # Per-provider model and voice history, which the page does not show
    history: dict[str, dict] = field(default_factory=dict)


def _is_same(a: Any, b: Any) -> bool:
    """Compare JSON values. Python would also say that 1 is the same as true."""
    if isinstance(a, dict) and isinstance(b, dict):
        return a.keys() == b.keys() and all(_is_same(a[key], b[key]) for key in a)
    if isinstance(a, list) and isinstance(b, list):
        return len(a) == len(b) and all(map(_is_same, a, b))
    return a == b and isinstance(a, bool) == isinstance(b, bool)


def _is_id(value: Any) -> bool:
    return isinstance(value, str) and value.isdecimal() and len(value) <= 20


def _texts(key: str, raw: Any) -> set[str]:
    """Return the prompts or topics in a stored value that has a length limit."""
    if key == "presets":
        return {*load_object(raw).values()}
    return {*raw} if key == "random_messages_prompts" else {raw or ""}


async def list_models(cog: MixinMeta) -> list[str]:
    return await asyncio.wait_for(list_llm_models(cog.services), MODEL_LIST_TIMEOUT)


def parse_changes(data: str) -> list[dict]:
    """Read the changes that the page sent."""
    try:
        changes = json.loads(data)
    except (ValueError, RecursionError):
        changes = None
    if not isinstance(changes, list) or not all(
        isinstance(change, dict) for change in changes
    ):
        raise ChangesError("The bot could not read those changes. Reload the page.")
    if len(changes) > MAX_CHANGES:
        raise ChangesError(f"You can save up to {MAX_CHANGES} changes at once.")
    return changes


class ChangePlanner:
    """Checks changes from the page against the bot's current settings."""

    def __init__(
        self,
        cog: MixinMeta,
        prefix: str,
        guild: discord.Guild | None,
        access: frozenset[str],
        viewer: discord.Member | None,
    ):
        self.cog = cog
        self.prefix = prefix
        self.guild = guild
        self.access = access
        # Only set if this member cannot use channels that are hidden from them
        self.viewer = viewer
        self.config = cog.config
        self.plan = ChangePlan()
        self.problems: list[str] = []
        self.guild_values: dict[str, Any] = {}
        self.global_values: dict[str, Any] = {}
        self._models: list[str] | None = None
        self._unknown_members = 0

    async def build(self, raw_changes: list[dict]) -> ChangePlan:
        # Without a server only bot-wide settings can change, so its checks pass
        self.guild_values = (
            await self.config.guild(self.guild).all() if self.guild else DEFAULT_GUILD
        )
        self.global_values = await self.config.all()

        seen = set()
        for raw in raw_changes:
            change = await self._read_change(raw)
            if change is None:
                continue
            if change.setting in seen:
                self.problems.append(f"{change.label}: appears more than once")
                continue
            seen.add(change.setting)
            if change.old_raw != change.new_raw:
                self.plan.changes.append(change)

        if not self.problems:
            await self._add_automatic_changes()
            empty_allowlist = self.guild and not (
                self._final("roles_whitelist") or self._final("members_whitelist")
            )
            clears = [
                c
                for c in self.plan.changes
                if c.field.key == "custom_text_prompt" and c.new_raw is None
            ]
            for change in self.plan.changes:
                if not can_change(change, self.access, empty_allowlist=empty_allowlist):
                    self.problems.append(
                        Problem.about(
                            change.setting,
                            change.label,
                            "you do not have permission for this action",
                        )
                    )
                elif (
                    change in clears
                    and len(clears) > 1
                    and OWNER not in self.access
                    and "prompt reset_all" not in self.access
                ):
                    self.problems.append(
                        Problem.about(
                            change.setting,
                            change.label,
                            "you cannot reset multiple prompts at once",
                        )
                    )
            if self.problems:
                raise ChangesError(*self.problems)
            if self.guild:
                await self._check_references()
            await self._check_lengths()
            await self._check_replies()
            await self._check_models()
            await self._check_media()
            await self._check_tools()
            await self._check_response()
            await self._check_consent()
        if self.problems:
            raise ChangesError(*self.problems)
        return self.plan

    async def _read_change(self, raw: dict) -> Change | None:
        scope, key = raw.get("scope"), raw.get("key")
        item = (
            find_field(scope, key)
            if isinstance(scope, str) and isinstance(key, str)
            else None
        )
        if item is None or (scope == GLOBAL) != (self.guild is None):
            self.problems.append(f"Unknown setting: {str(key)[:60]}")
            return None
        if not visible(item, self.access, scope):
            target = raw.get("id")
            target_id = (
                int(target) if _is_id(target) else self.guild.id if self.guild else 0
            )
            self.problems.append(
                Problem.about(
                    (scope, target_id, key),
                    item.label,
                    "you cannot change this setting",
                )
            )
            return None

        raw_id = raw.get("id")
        target = await self._find_target(scope, raw_id, clears=raw.get("new") is None)
        if target is None:
            target_id = int(raw_id) if _is_id(raw_id) else 0
            self.problems.append(
                Problem.about(
                    (scope, target_id, key),
                    item.label,
                    f"that {scope} is not in this server",
                )
            )
            return None
        target_id, target_name = target

        override = scope not in (GLOBAL, GUILD)
        group = config_group(self.config, self.guild, scope, target_id)
        old_raw = known = await getattr(group, key)()
        if key == "removelist_regexes":
            # Undo can put back patterns that were accepted before
            known = [
                *old_raw,
                *chain(*_replaced.get((self.guild.id, scope, target_id, key), ())),
            ]
        try:
            new_raw = item.from_page(raw.get("new"), known, override=override)
        except InvalidValueError as error:
            self.problems.append(
                Problem.about(
                    (scope, target_id, key),
                    f"{target_name} - {item.label}",
                    str(error),
                )
            )
            return None

        current = item.to_page(old_raw, override=override)
        if _is_same(item.to_page(new_raw, override=override), current):
            new_raw = old_raw
        return Change(
            field=item,
            scope=scope,
            target_id=target_id,
            target_name=target_name,
            old_raw=old_raw,
            new_raw=new_raw,
            outdated=not _is_same(raw.get("old"), current),
        )

    async def _find_target(
        self, scope: str, raw_id: Any, *, clears: bool
    ) -> tuple[int, str] | None:
        if scope == GLOBAL:
            return 0, "Bot-wide"
        if scope == GUILD:
            return self.guild.id, "Server"
        if not _is_id(raw_id):
            return None
        target_id = int(raw_id)
        if scope == CHANNEL:
            channel = self.guild.get_channel(target_id)
            if is_visible(channel, self.viewer):
                return target_id, f"#{channel.name}"
        elif scope == ROLE:
            role = self.guild.get_role(target_id)
            if role:
                return target_id, f"@{role.name}"
        elif scope == MEMBER:
            if clears and OWNER in self.access:
                # Members who left can still have overrides. Channels and roles are not
                # stored per server, so clearing unknown ones could reach another server.
                member = self.guild.get_member(target_id)
                return target_id, member.display_name if member else str(target_id)
            member = await self._find_member(target_id)
            if member:
                return target_id, member.display_name
        return None

    async def _find_member(self, member_id: int) -> discord.Member | None:
        member = self.guild.get_member(member_id)
        if member:
            return member
        # Each lookup is a request to Discord
        if self._unknown_members >= MAX_UNKNOWN_MEMBERS:
            return None
        try:
            return await self.guild.fetch_member(member_id)
        except discord.HTTPException:
            self._unknown_members += 1
            return None

    def _change(self, key: str, scope: str = GUILD) -> Change | None:
        for change in self.plan.changes:
            if change.scope == scope and change.field.key == key:
                return change
        return None

    def _final(self, key: str, scope: str = GUILD) -> Any:
        """Return a server or bot-wide value as it will be after saving."""
        change = self._change(key, scope)
        if change:
            return change.new_raw
        return (self.global_values if scope == GLOBAL else self.guild_values)[key]

    def _problem(self, key: str, message: str, scope: str = GUILD) -> None:
        problem = Problem.about(
            (scope, 0 if scope == GLOBAL else self.guild.id, key),
            find_field(scope, key).label,
            message,
        )
        if problem not in self.problems:
            self.problems.append(problem)

    def _add_automatic(self, key: str, new_raw: Any, scope: str = GUILD) -> None:
        old_raw = self._final(key, scope)
        if self._change(key, scope) or old_raw == new_raw:
            return
        self.plan.changes.append(
            Change(
                field=find_field(scope, key),
                scope=scope,
                target_id=0 if scope == GLOBAL else self.guild.id,
                target_name="Bot-wide" if scope == GLOBAL else "Server",
                old_raw=old_raw,
                new_raw=new_raw,
                automatic=True,
            )
        )

    async def _add_automatic_changes(self) -> None:
        """Follow provider changes with the matching model, like the commands do."""
        change = self._change("scan_audio_provider")
        if change:
            history = dict(self.guild_values["scan_audio_provider_history"])
            previous = (change.old_raw or DEFAULT_STT_PROVIDER).lower()
            history[previous] = self.guild_values["scan_audio_model"]
            self.plan.history["scan_audio_provider_history"] = history
            self._add_automatic(
                "scan_audio_model",
                history.get(change.new_raw) or STT_DEFAULT_MODELS.get(change.new_raw),
            )

        change = self._change("function_calling_voice_provider")
        if change:
            history = dict(self.guild_values["function_calling_voice_provider_history"])
            if change.old_raw:
                history[change.old_raw.strip().lower()] = {
                    "model": self.guild_values["function_calling_voice_model"],
                    "voice": self.guild_values["function_calling_voice"],
                }
            self.plan.history["function_calling_voice_provider_history"] = history
            saved = history.get(change.new_raw) or {}
            self._add_automatic(
                "function_calling_voice_model",
                saved.get("model") or TTS_DEFAULT_MODELS.get(change.new_raw),
            )
            self._add_automatic(
                "function_calling_voice",
                saved.get("voice") or TTS_DEFAULT_VOICES.get(change.new_raw),
            )

        change = self._change("decision_provider", GLOBAL)
        if change:
            endpoint = self.global_values["custom_openai_endpoint"]
            if get_decision_provider_name(
                change.old_raw, endpoint
            ) != get_decision_provider_name(change.new_raw, endpoint):
                self._add_automatic("decision_model", None, GLOBAL)

    async def _check_references(self) -> None:
        """New channel, role and member entries must exist in the server."""
        for key, exists in (
            (
                "channels_whitelist",
                lambda item: is_visible(self.guild.get_channel(item), self.viewer),
            ),
            ("roles_whitelist", self.guild.get_role),
        ):
            change = self._change(key)
            if change:
                if (
                    key == "channels_whitelist"
                    and OWNER not in self.access
                    and set(change.new_raw) - set(change.old_raw)
                ):
                    self._problem(key, "only the bot owner can add channels")
                for item in set(change.new_raw) - set(change.old_raw):
                    if not exists(item):
                        self._problem(key, f"{item} is not in this server")

        change = self._change("members_whitelist")
        if change:
            for item in set(change.new_raw) - set(change.old_raw):
                if not await self._find_member(item):
                    self._problem("members_whitelist", f"{item} is not in this server")

        change = self._change("mcp_enabled_servers")
        if change:
            known = self.global_values["mcp_servers"]
            for item in set(change.new_raw) - set(change.old_raw):
                if item not in known:
                    self._problem("mcp_enabled_servers", f"{item[:40]} does not exist")

        change = self._change("presets")
        if change:
            old, new = load_object(change.old_raw), load_object(change.new_raw)
            channel_names = {channel.name.lower() for channel in self.guild.channels}
            for name in new.keys() - old.keys():
                if name.lower() in channel_names:
                    self._problem(
                        "presets",
                        f'"{name[:40]}" is already a channel name in this server',
                    )

    async def _check_lengths(self) -> None:
        """Hold new text from admins to the limits that the owner set."""
        if OWNER in self.access:
            return
        for change in self.plan.changes:
            key = change.field.key
            if key not in LENGTH_LIMITS:
                continue
            longest = self.global_values[LENGTH_LIMITS[key]]
            # Use sends the prompt text. Only exact matches to saved server
            # presets can bypass the limit, never a new draft in this request.
            if (
                key == "custom_text_prompt"
                and change.scope != GLOBAL
                and change.new_raw in load_object(self.guild_values["presets"]).values()
            ):
                continue
            if key == "presets":
                previous = load_object(change.old_raw)
                added = {
                    text
                    for name, text in load_object(change.new_raw).items()
                    if previous.get(name) != text
                }
            else:
                added = _texts(key, change.new_raw) - _texts(key, change.old_raw)
            if any(len(text) > longest for text in added):
                self.problems.append(
                    Problem.about(
                        change.setting,
                        change.label,
                        f"this text is too long. The limit is {longest} characters",
                    )
                )

    async def _check_replies(self) -> None:
        server_mode = ReplyMode.from_raw(self._final("reply_mode"))
        channel_modes = {
            change.target_id: change.new_raw
            for change in self.plan.changes
            if change.scope == CHANNEL and change.field.key == "reply_mode"
        }
        for change in self.plan.changes:
            # Clearing an override is allowed in either mode, like the commands
            if change.field.key not in CHANCE_KEYS or change.new_raw is None:
                continue
            mode = server_mode
            if change.scope == CHANNEL:
                raw = (
                    channel_modes[change.target_id]
                    if change.target_id in channel_modes
                    else await self.config.channel_from_id(
                        change.target_id
                    ).reply_mode()
                )
                mode = ReplyMode.from_raw(raw) if raw is not None else server_mode
            allowed = (None, *_replaced.get((self.guild.id, *change.setting), ()))
            if mode is ReplyMode.DECISION and change.new_raw not in allowed:
                self.problems.append(
                    Problem.about(
                        change.setting,
                        change.label,
                        "you cannot change this while Reply mode is Decision model",
                    )
                )

        provider_change = self._change("decision_provider", GLOBAL)
        mode_change = next(
            (
                change
                for change in self.plan.changes
                if change.field.key == "reply_mode"
                and change.new_raw == ReplyMode.DECISION.value
            ),
            None,
        )
        if not mode_change and not (provider_change and provider_change.new_raw):
            return
        change = mode_change or provider_change
        provider = get_decision_provider_name(
            self._final("decision_provider", GLOBAL),
            self.global_values["custom_openai_endpoint"],
        )
        if provider is None:
            self.problems.append(
                Problem.about(
                    change.setting,
                    change.label,
                    "the chat endpoint has no decision model, so set Decision "
                    "provider on the Bot Defaults page",
                )
            )
        else:
            await self._check_key(change, provider)

    async def _check_models(self) -> None:
        for key, scope in (
            ("model", GUILD),
            ("scan_images_model", GUILD),
            ("default_model", GLOBAL),
        ):
            change = self._change(key, scope)
            if not change or change.new_raw is None:
                continue
            if self._models is None:
                try:
                    self._models = await list_models(self.cog)
                except Exception:
                    logger.exception("Could not list models to check a change")
                    self._problem(
                        key,
                        "the bot could not check the model because the provider did "
                        "not respond",
                        scope,
                    )
                    return
            if change.new_raw not in self._models:
                self._problem(
                    key, f"{change.new_raw[:80]} is not an available model", scope
                )

    async def _check_media(self) -> None:
        change = self._change("scan_audio_provider") or self._change("scan_audio")
        if change and (
            change.field.key == "scan_audio_provider" or self._final("scan_audio")
        ):
            provider = self._final("scan_audio_provider") or DEFAULT_STT_PROVIDER
            alternate = (
                "Or switch Audio provider." if change.field.key == "scan_audio" else ""
            )
            await self._check_key(change, provider.lower(), alternate=alternate)

        model = self._final("scan_images_model") or self._chat_model()
        if (
            self._final("scan_images")
            and any(
                self._change(key)
                for key in ("scan_images", "scan_images_model", "model")
            )
            and not get_model_info(model).supports_vision
        ):
            self.plan.warnings.append(f"{model} may not support images.")

    async def _check_tools(self) -> None:
        change = tools = self._change("function_calling_functions")
        added = set(change.new_raw) - set(change.old_raw or []) if change else set()
        enabled = self._final("function_calling_functions") or []
        endpoint = self.global_values["custom_openai_endpoint"]

        provider = self._final("function_calling_search_provider")
        if names.SEARCH_WEB in added or self._change(
            "function_calling_search_provider"
        ):
            if provider == SEARCH_NATIVE and (
                endpoint == CODEX_ENDPOINT_MODE
                or get_openai_compat_kind(endpoint)
                not in {CompatEndpointKind.OPENAI, CompatEndpointKind.OPENROUTER}
            ):
                self._problem(
                    "function_calling_search_provider",
                    "native search needs an OpenAI or OpenRouter endpoint",
                )
            if provider in PROVIDER_KEY_SERVICES:
                await self._check_key(
                    self._change("function_calling_search_provider") or tools,
                    PROVIDER_KEY_SERVICES[provider],
                )
        if (
            provider == SEARXNG
            and names.SEARCH_WEB in enabled
            and not self._final("function_calling_search_endpoint")
            and (
                names.SEARCH_WEB in added
                or self._change("function_calling_search_provider")
                or self._change("function_calling_search_endpoint")
            )
        ):
            self._problem(
                "function_calling_search_endpoint",
                "fill in SearXNG endpoint first",
            )

        if names.OPEN_URL in added or self._change("function_calling_scrape_provider"):
            provider = self._final("function_calling_scrape_provider")
            if provider == SCRAPE_NATIVE and not is_openrouter_endpoint(endpoint):
                self._problem(
                    "function_calling_scrape_provider",
                    "native web page reading needs an OpenRouter endpoint",
                )
            if provider == FIRECRAWL:
                await self._check_key(
                    self._change("function_calling_scrape_provider") or tools, provider
                )

        if names.VOICE_REQUEST in added or self._change(
            "function_calling_voice_provider"
        ):
            provider = self._final("function_calling_voice_provider")
            await self._check_key(
                self._change("function_calling_voice_provider") or tools,
                provider.strip().lower(),
            )
        if names.ASK_WOLFRAM_ALPHA in added:
            await self._check_key(tools, "wolfram_alpha")
        if names.RUN_PYTHON_CODE in added:
            await self._check_key(tools, "modal")

        servers = self._change("mcp_enabled_servers")
        added_servers = servers and set(servers.new_raw) - set(servers.old_raw)
        if not self._final("function_calling"):
            if added:
                self._problem("function_calling_functions", "turn on Allow tools first")
            if added_servers:
                self._problem("mcp_enabled_servers", "turn on Allow tools first")
        if (
            self._final("function_calling")
            and (self._change("function_calling") or self._change("model"))
            and not get_model_info(self._chat_model()).supports_tools
        ):
            self.plan.warnings.append(f"{self._chat_model()} may not support tools.")
        if names.SAVE_MEMORY in added and not self._final("query_memories"):
            self.plan.warnings.append(
                "The bot will not add saved memories to replies automatically until "
                "Use saved memories is on."
            )

    async def _check_response(self) -> None:
        if not (self._change("parameters") or self._change("weights")):
            return
        parameters = load_object(self._final("parameters"))
        weights = load_object(self._final("weights"))
        if parameters.get("logit_bias") and weights:
            self._problem(
                "weights",
                "clear Word weights or remove logit_bias from Custom model parameters",
            )

    async def _check_consent(self) -> None:
        notice = self._change("optin_disable_embed")
        if notice and notice.new_raw:
            self.plan.warnings.append(
                "Members who have not opted in will not know that the bot ignores them."
            )
        change = self._change("optin_by_default")
        if not change or not change.new_raw:
            return
        count = await self.cog._get_guild_member_count(self.guild)
        if count is None:
            self._problem(
                "optin_by_default", "the bot could not check the member count"
            )
        elif count > MAX_OPTIN_MEMBERS:
            self._problem(
                "optin_by_default",
                f"this setting is only available in servers with up to "
                f"{MAX_OPTIN_MEMBERS} members",
            )

    def _chat_model(self) -> str:
        return self._final("model") or self._final("default_model", GLOBAL)

    async def _check_key(
        self, change: Change, provider: str, *, alternate: str = ""
    ) -> None:
        """Report *change* if the API key that it needs is not set."""
        message = await missing_key_message(self.cog.bot, self.prefix, provider)
        if message:
            if alternate:
                message = f"{message} {alternate}"
            self.problems.append(Problem.about(change.setting, change.label, message))


async def save_changes(
    cog: MixinMeta, guild: discord.Guild | None, plan: ChangePlan, when: datetime
) -> None:
    """Save a reviewed plan, unless a setting changed since the review."""
    async with _save_lock:
        await _write_changes(cog, guild, plan, when)
    # In the background, because a server that does not answer can take a minute
    for change in plan.changes:
        if change.field.key == "mcp_enabled_servers":
            for server in set(change.old_raw) - set(change.new_raw):
                task = asyncio.create_task(_disconnect_mcp(cog, guild.id, server))
                _mcp_tasks.add(task)
                task.add_done_callback(_mcp_tasks.discard)


async def _disconnect_mcp(cog: MixinMeta, guild_id: int, server: str) -> None:
    try:
        await cog.services.mcp.invalidate(guild_id, server)
    except Exception:
        logger.exception("Could not close the connection to MCP server %s", server)


async def _write_changes(
    cog: MixinMeta, guild: discord.Guild | None, plan: ChangePlan, when: datetime
) -> None:
    groups = []
    for change in plan.changes:
        group = config_group(cog.config, guild, change.scope, change.target_id)
        if await getattr(group, change.field.key)() != change.old_raw:
            raise ChangesError(f"{change.label} changed during review. Try again.")
        groups.append(group)

    services = cog.services
    for change, group in zip(plan.changes, groups):
        key = change.field.key
        if key == "ignore_regex":
            await services.ignore_regex_cache.set_ignore_regex(guild, change.new_raw)
        else:
            await getattr(group, key).set(change.new_raw)
        if guild and (key in CHANCE_KEYS or key == "removelist_regexes"):
            _replaced.setdefault(
                (guild.id, *change.setting), deque(maxlen=MAX_REPLACED)
            ).append(change.old_raw)

        if key == "custom_text_prompt" and change.scope != GLOBAL:
            services.override_prompt_start_time[guild.id] = when
        elif key == "default_model":
            services.context_cache.clear()
        elif key == "openai_endpoint_request_timeout":
            await invalidate_openai_client(services)

    for key, history in plan.history.items():
        await getattr(cog.config.guild(guild), key).set(history)
