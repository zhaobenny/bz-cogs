"""Describes every setting the settings page can edit.

The page renders whatever this module describes, so a new setting only needs a
``Field`` here. It leaves out what needs a live check, a login or user consent
(endpoint, MCP servers, opt-ins), and what the cog maintains itself (history).
"""

from __future__ import annotations

import json
import math
import re
from dataclasses import dataclass
from typing import Any

from aiuser.config.defaults import DEFAULT_GLOBAL, DEFAULT_GUILD
from aiuser.functions import names
from aiuser.functions.scrape.providers import NATIVE as SCRAPE_NATIVE
from aiuser.functions.scrape.providers import PROVIDERS as SCRAPE_PROVIDERS
from aiuser.functions.search.providers import NATIVE as SEARCH_NATIVE
from aiuser.functions.search.providers import PROVIDERS as SEARCH_PROVIDERS
from aiuser.functions.search.providers import SEARXNG
from aiuser.providers.decision import DECISION_PROVIDERS
from aiuser.providers.speech.stt import PROVIDERS as STT_PROVIDERS
from aiuser.providers.speech.tts import PROVIDERS as TTS_PROVIDERS
from aiuser.settings.functions.status import format_provider_name
from aiuser.types.enums import ReplyMode

GLOBAL = "global"
GUILD = "guild"
CHANNEL = "channel"
ROLE = "role"
MEMBER = "member"
OVERRIDE_SCOPES = (CHANNEL, ROLE, MEMBER)

# Who can use a setting, which matches the check on its command
OWNER = "owner"
ADMIN = "admin"
MANAGER = "manager"  # needs Manage Server itself, the admin role is not enough

MEGABYTE = 1024 * 1024
IMAGE_PREPROMPT_LIMIT = 3200
# Generous, because commands are held to the length of a Discord message
MAX_PATTERN_LENGTH = 4000
MAX_PRESET_NAME_LENGTH = 4000
MAX_LIST_LENGTH = 100_000
MAX_INTEGER = 1_000_000_000
RESERVED_PARAMETERS = ("model", "messages", "stream")

# setting -> the bot-wide setting with its limit for admins
LENGTH_LIMITS = {
    "custom_text_prompt": "max_prompt_length",
    "presets": "max_prompt_length",
    "random_messages_prompts": "max_random_prompt_length",
}

# The commands toggle these tools together, so the page does too.
TOOL_GROUPS: dict[str, tuple[str, tuple[str, ...]]] = {
    "no_response": ("Choose not to respond", (names.DO_NOT_RESPOND,)),
    "reactions": ("Add reactions", (names.ADD_REACTION,)),
    "discord_info": ("Read Discord information", (names.GET_DISCORD_INFO,)),
    "search": ("Search the web", (names.SEARCH_WEB,)),
    "scrape": ("Read web pages", (names.OPEN_URL,)),
    "image": ("Generate images", (names.IMAGE_REQUEST,)),
    "voice": ("Voice messages", (names.VOICE_REQUEST,)),
    "memory": ("Save and read memories", (names.SAVE_MEMORY, names.READ_MEMORY)),
    "weather": ("Weather forecasts", (names.GET_WEATHER,)),
    "daytime": ("Daytime lookup", (names.IS_DAYTIME,)),
    "wolfram_alpha": ("Wolfram Alpha", (names.ASK_WOLFRAM_ALPHA,)),
    "code_runner": ("Run Python code", (names.RUN_PYTHON_CODE,)),
}
_GROUPED_TOOLS = {tool for _, tools in TOOL_GROUPS.values() for tool in tools}

SECTIONS = (
    ("prompts", "Prompts"),
    ("replies", "Replies"),
    ("access", "Access"),
    ("context", "Model and context"),
    ("media", "Images and audio"),
    ("tools", "Tools"),
    ("random", "Random messages"),
    ("bot", "Bot-wide"),
)

_ID_PATTERN = re.compile(r"\d{15,20}")


class InvalidValueError(ValueError):
    """A page value that a setting does not accept."""


@dataclass(frozen=True)
class Field:
    key: str
    section: str
    label: str
    type: str
    help: str = ""
    scope: str = GUILD
    access: str = OWNER
    overrides: tuple[str, ...] = ()
    nullable: bool = False
    empty_label: str = ""
    unit: str = ""
    minimum: float | None = None
    maximum: float | None = None
    max_length: int | None = None
    choices: tuple[tuple[str, str], ...] = ()
    regex: bool = False
    # (key, value): the page disables this field while the other has that value
    disabled_when: tuple[str, str] | None = None
    # Fields in the same group share a panel; without one a field gets its own
    group: str = ""
    # The page says this field has no effect while this on/off field is off
    requires: str = ""
    # The same for (key, value) pairs: a choice, or a tool that has to be selected
    requires_values: tuple[tuple[str, str], ...] = ()

    @property
    def default(self) -> Any:
        return (DEFAULT_GLOBAL if self.scope == GLOBAL else DEFAULT_GUILD)[self.key]

    def describe(
        self, dynamic_choices: dict[str, list[str]], max_length: int | None = None
    ) -> dict[str, Any]:
        choices = self.choices or tuple(
            (value, value) for value in dynamic_choices.get(self.type, ())
        )
        return {
            "key": self.key,
            "section": self.section,
            "label": self.label,
            "type": self.type,
            "help": self.help,
            "scope": self.scope,
            "overrides": list(self.overrides),
            "nullable": self.nullable,
            "empty_label": self.empty_label,
            "unit": self.unit,
            "min": self.minimum,
            "max": self.maximum,
            "max_length": max_length or self.max_length,
            "choices": [{"value": value, "label": label} for value, label in choices],
            "disabled_when": list(self.disabled_when) if self.disabled_when else None,
            "group": self.group,
            "requires": self.requires,
            "requires_values": [list(pair) for pair in self.requires_values],
        }

    def to_page(self, raw: Any, *, override: bool = False) -> Any:
        """Convert a stored config value to the value shown on the page."""
        if raw is None:
            if override or self.nullable:
                return None
            raw = self.default
            if raw is None:
                return None
        if self.type == "percent":
            return round(raw * 100, 6)
        if self.type == "megabytes":
            return round(raw / MEGABYTE, 6)
        if self.type == "inverted_bool":
            return not raw
        if self.type in ("channels", "roles", "members", "ids"):
            return [str(value) for value in raw]
        if self.type == "tools":
            return [
                group
                for group, (_, tools) in TOOL_GROUPS.items()
                if all(tool in raw for tool in tools)
            ]
        if self.type in ("json", "presets"):
            return load_object(raw)
        return raw

    def from_page(self, value: Any, current: Any, *, override: bool = False) -> Any:
        """Validate a page value and convert it for config. Raises InvalidValueError."""
        if value is None:
            if override or self.nullable:
                return None
            raise InvalidValueError("enter a value")
        return getattr(self, f"_parse_{self.type}")(value, current)

    def _parse_bool(self, value, _):
        if not isinstance(value, bool):
            raise InvalidValueError("this setting must be on or off")
        return value

    def _parse_inverted_bool(self, value, _):
        return not self._parse_bool(value, _)

    def _parse_number(self, value, _):
        if (
            isinstance(value, bool)
            or not isinstance(value, (int, float))
            or not math.isfinite(value)
        ):
            raise InvalidValueError("enter a number")
        if self.minimum is not None and value < self.minimum:
            raise InvalidValueError(f"enter {self.minimum:g} or more")
        if self.maximum is not None and value > self.maximum:
            raise InvalidValueError(f"enter {self.maximum:g} or less")
        return value

    def _parse_int(self, value, _):
        value = self._parse_number(value, _)
        if value != int(value):
            raise InvalidValueError("enter a whole number")
        if value > MAX_INTEGER:
            raise InvalidValueError(f"enter {MAX_INTEGER} or less")
        return int(value)

    def _parse_percent(self, value, _):
        return self._parse_number(value, _) / 100

    def _parse_megabytes(self, value, _):
        value = self._parse_number(value, _)
        if value <= 0:
            raise InvalidValueError("enter more than 0")
        value *= MEGABYTE
        if not math.isfinite(value):
            raise InvalidValueError("this number is too large")
        return value

    def _parse_text(self, value, _):
        if not isinstance(value, str):
            raise InvalidValueError("enter text")
        if not value.strip():
            if self.nullable:
                return None
            raise InvalidValueError("this field cannot be empty")
        if self.max_length and len(value) > self.max_length:
            raise InvalidValueError(
                f"this text is {len(value)} characters. The limit is {self.max_length}"
            )
        if self.regex:
            _check_regex(value)
        return value

    def _parse_line(self, value, _):
        value = self._parse_text(value, _)
        return value.strip() if value else value

    _parse_model = _parse_line

    def _parse_choice(self, value, _):
        if value not in [choice for choice, _label in self.choices]:
            raise InvalidValueError("choose one of the available options")
        return value

    def _parse_texts(self, value, current):
        items = _string_list(value)
        if any(not item.strip() for item in items):
            raise InvalidValueError("remove empty entries")
        if self.regex:
            # A long pattern can take a second to compile, which holds up the bot
            added = [item for item in items if item not in (current or ())]
            if sum(map(len, added)) > MAX_PATTERN_LENGTH:
                raise InvalidValueError(
                    f"add up to {MAX_PATTERN_LENGTH} characters of patterns at a time"
                )
            for item in added:
                _check_regex(item)
        return items

    def _parse_ids(self, value, _):
        items = _string_list(value)
        for item in items:
            if not _ID_PATTERN.fullmatch(item):
                raise InvalidValueError(f"the ID {item[:40]} is not valid")
        return [int(item) for item in items]

    _parse_channels = _parse_ids
    _parse_roles = _parse_ids
    _parse_members = _parse_ids

    def _parse_mcp(self, value, _):
        return _string_list(value)

    def _parse_tools(self, value, current):
        groups = _string_list(value)
        unknown = [group for group in groups if group not in TOOL_GROUPS]
        if unknown:
            raise InvalidValueError(f"the tool {unknown[0][:40]} does not exist")
        current = current or []
        # The page shows these as off, so they stay unless their group is turned on
        partial = {
            tool
            for _, tools in TOOL_GROUPS.values()
            if not all(tool in current for tool in tools)
            for tool in tools
        }
        enabled = {tool for group in groups for tool in TOOL_GROUPS[group][1]}
        kept = [
            tool
            for tool in current
            if tool in enabled or tool in partial or tool not in _GROUPED_TOOLS
        ]
        return kept + [
            tool
            for _, tools in TOOL_GROUPS.values()
            for tool in tools
            if tool in enabled and tool not in kept
        ]

    def _parse_presets(self, value, _):
        if not isinstance(value, dict):
            raise InvalidValueError("enter a list of named prompts")
        for name, prompt in value.items():
            if name != name.strip():
                raise InvalidValueError("remove spaces around the preset name")
            if not name.strip():
                raise InvalidValueError("every preset needs a name")
            if len(name) > MAX_PRESET_NAME_LENGTH:
                raise InvalidValueError("a preset name is too long")
            if not isinstance(prompt, str) or not prompt.strip():
                raise InvalidValueError(f'preset "{name[:40]}" needs a prompt')
        return json.dumps(value)

    def _parse_json(self, value, _):
        if not isinstance(value, dict):
            raise InvalidValueError("enter a JSON object")
        if self.key == "parameters":
            reserved = [key for key in RESERVED_PARAMETERS if key in value]
            if reserved:
                raise InvalidValueError(
                    f"remove {', '.join(reserved)}. The bot sets these automatically"
                )
        elif self.key == "weights":
            for token, weight in value.items():
                if not re.fullmatch(r"[0-9]+", token):
                    raise InvalidValueError(f"the token ID {token[:40]} is not valid")
                if (
                    isinstance(weight, bool)
                    or not isinstance(weight, (int, float))
                    or not -100 <= weight <= 100
                ):
                    raise InvalidValueError("weights must be from -100 to 100")
        try:
            return json.dumps(value, allow_nan=False) if value else None
        except ValueError as error:
            raise InvalidValueError("a number in the JSON is too large") from error


def load_object(raw: Any) -> dict:
    try:
        value = json.loads(raw or "{}")
    except (TypeError, json.JSONDecodeError):
        return {}
    return value if isinstance(value, dict) else {}


def _string_list(value: Any) -> list[str]:
    if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
        raise InvalidValueError("this value must be a list")
    if sum(map(len, value)) > MAX_LIST_LENGTH:
        raise InvalidValueError("this list is too long")
    return list(dict.fromkeys(value))


def _check_regex(pattern: str) -> None:
    if len(pattern) > MAX_PATTERN_LENGTH:
        raise InvalidValueError("this pattern is too long")
    try:
        re.compile(pattern)
    except (re.error, OverflowError, RecursionError) as error:
        raise InvalidValueError(
            f'the pattern "{pattern[:60]}" is not a valid regex, {error}'
        ) from error


def _providers(values) -> tuple[tuple[str, str], ...]:
    return tuple((value, format_provider_name(value)) for value in values)


_IN_DECISION_MODE = ("reply_mode", ReplyMode.DECISION.value)

FIELDS = (
    # Prompts
    Field(
        "custom_text_prompt",
        "prompts",
        "Prompt",
        "text",
        "Tells the bot who it is and how to talk.",
        overrides=OVERRIDE_SCOPES,
        nullable=True,
        empty_label="Bot-wide default prompt",
        access=ADMIN,
    ),
    Field(
        "presets",
        "prompts",
        "Presets",
        "presets",
        "Pick one to replace the prompt above, or run `[p]aiuser prompt set <name>`.",
        access=ADMIN,
    ),
    # Replies
    Field(
        "reply_mode",
        "replies",
        "Reply mode",
        "choice",
        "Reply by random chance, or let a decision model choose.",
        overrides=(CHANNEL,),
        choices=(
            (ReplyMode.CHANCE.value, "Random chance"),
            (ReplyMode.DECISION.value, "Decision model"),
        ),
        group="When to reply",
    ),
    Field(
        "reply_percent",
        "replies",
        "Reply chance",
        "percent",
        overrides=OVERRIDE_SCOPES,
        unit="%",
        minimum=0,
        maximum=100,
        disabled_when=_IN_DECISION_MODE,
        group="When to reply",
    ),
    Field(
        "reply_to_mentions_replies",
        "replies",
        "Always reply when mentioned",
        "bool",
        "The bot answers every message that @mentions it or replies to it. When off, it "
        "treats them like any other message.",
        overrides=OVERRIDE_SCOPES,
        group="When to reply",
    ),
    Field(
        "conversation_reply_percent",
        "replies",
        "Follow-up chance",
        "percent",
        "Chance to reply again during an active conversation.",
        overrides=OVERRIDE_SCOPES,
        unit="%",
        minimum=0,
        maximum=100,
        disabled_when=_IN_DECISION_MODE,
        group="When to reply",
    ),
    Field(
        "conversation_reply_time",
        "replies",
        "Follow-up window",
        "int",
        "How long after a reply the follow-up chance applies.",
        overrides=OVERRIDE_SCOPES,
        unit="seconds",
        minimum=0,
        disabled_when=_IN_DECISION_MODE,
        group="When to reply",
    ),
    Field(
        "messages_min_length",
        "replies",
        "Minimum message length",
        "int",
        overrides=OVERRIDE_SCOPES,
        unit="characters",
        minimum=0,
        group="When to reply",
        access=ADMIN,
    ),
    Field(
        "always_reply_on_words",
        "replies",
        "Trigger words",
        "texts",
        "The bot always replies to messages with one of these.",
        overrides=OVERRIDE_SCOPES,
        group="Words and patterns",
    ),
    Field(
        "ignore_regex",
        "replies",
        "Ignore pattern",
        "text",
        "The bot skips messages that match this regex.",
        nullable=True,
        empty_label="None",
        regex=True,
        group="Words and patterns",
        access=ADMIN,
    ),
    Field(
        "grok_trigger",
        "replies",
        "Grok phrase trigger",
        "bool",
        'Reply to phrases like "grok is this true".',
        group="Words and patterns",
    ),
    Field(
        "removelist_regexes",
        "replies",
        "Removed patterns",
        "texts",
        "The bot removes text matching these regexes from replies. You can use "
        "`{botname}` and `{authorname}`.",
        regex=True,
        group="Words and patterns",
        access=ADMIN,
    ),
    Field(
        "message_burst_idle_seconds",
        "replies",
        "Burst quiet time",
        "int",
        "How long the channel has to be quiet before the bot replies.",
        unit="seconds",
        minimum=1,
        group="Message bursts",
    ),
    Field(
        "message_burst_max_seconds",
        "replies",
        "Burst maximum time",
        "int",
        "The bot stops waiting after this long, even if messages keep coming.",
        unit="seconds",
        minimum=1,
        group="Message bursts",
    ),
    # Access
    Field(
        "channels_whitelist",
        "access",
        "Enabled reply channels",
        "channels",
        "The bot only replies in selected channels. If none are selected, it does "
        "not reply anywhere. Only the bot owner can add channels.",
        access=ADMIN,
    ),
    Field(
        "roles_whitelist",
        "access",
        "Allowed roles",
        "roles",
        group="Allowlist",
        access=ADMIN,
    ),
    Field(
        "members_whitelist",
        "access",
        "Allowed members",
        "members",
        group="Allowlist",
        access=ADMIN,
    ),
    Field(
        "reply_to_webhooks",
        "access",
        "Reply to webhooks and apps",
        "bool",
        "Treat messages from webhooks and other bots like messages from members.",
        overrides=OVERRIDE_SCOPES,
        group="Webhooks and commands",
        access=ADMIN,
    ),
    Field(
        "webhook_whitelist_enabled",
        "access",
        "Limit to specific webhooks and apps",
        "bool",
        "Ignore every webhook and app except the ones you list.",
        group="Webhooks and commands",
        requires="reply_to_webhooks",
        access=ADMIN,
    ),
    Field(
        "webhook_user_whitelist",
        "access",
        "Allowed webhook and app IDs",
        "ids",
        "While this list is empty, the bot ignores all of them.",
        group="Webhooks and commands",
        requires="webhook_whitelist_enabled",
        access=ADMIN,
    ),
    Field(
        "public_forget",
        "access",
        "Anyone can use the forget command",
        "bool",
        "The `[p]aiuser forget` command makes the bot forget the conversation so far. "
        "When off, only members with Manage Messages can use it.",
        group="Webhooks and commands",
        access=ADMIN,
    ),
    # Model and context
    Field(
        "model",
        "context",
        "Chat model",
        "model",
        nullable=True,
        empty_label="Bot-wide default model",
        group="Model",
    ),
    Field(
        "messages_backread",
        "context",
        "Context message limit",
        "int",
        "More messages use more tokens.",
        unit="messages",
        minimum=0,
        group="Message history",
    ),
    Field(
        "messages_backread_seconds",
        "context",
        "Context message gap",
        "int",
        "Stop reading history when the gap between two messages exceeds this limit.",
        unit="seconds",
        minimum=0,
        group="Message history",
    ),
    Field(
        "custom_model_tokens_limit",
        "context",
        "Context token limit",
        "int",
        "Leave it empty to use the size the model allows.",
        nullable=True,
        empty_label="Automatic",
        unit="tokens",
        minimum=1,
        group="Message history",
    ),
    Field(
        "compaction_enabled",
        "context",
        "Summarize older messages",
        "bool",
        "This saves tokens.",
        group="Summaries and memory",
    ),
    Field(
        "custom_compaction_prompt",
        "context",
        "Summary prompt",
        "text",
        nullable=True,
        empty_label="Built-in prompt",
        group="Summaries and memory",
        requires="compaction_enabled",
    ),
    Field(
        "query_memories",
        "context",
        "Use saved memories",
        "bool",
        "Adds memories that fit the conversation.",
        group="Summaries and memory",
        access=MANAGER,
    ),
    # Images and audio
    Field(
        "scan_images",
        "media",
        "Process images",
        "bool",
        "Send attached images to the model. The model must support images.",
        group="Images",
    ),
    Field(
        "scan_images_model",
        "media",
        "Image recognition model",
        "model",
        nullable=True,
        empty_label="Chat model",
        group="Images",
        requires="scan_images",
    ),
    Field(
        "scan_images_detail",
        "media",
        "Image detail",
        "choice",
        choices=(("low", "Low"), ("high", "High"), ("auto", "Automatic")),
        group="Images",
        requires="scan_images",
    ),
    Field(
        "max_image_size",
        "media",
        "Maximum image size",
        "megabytes",
        unit="MB",
        group="Images",
        requires="scan_images",
    ),
    Field(
        "function_calling_image_custom_endpoint",
        "media",
        "Image generation endpoint",
        "line",
        nullable=True,
        empty_label="Detected automatically",
        group="Image generation",
        requires="function_calling",
        requires_values=(("function_calling_functions", "image"),),
    ),
    Field(
        "function_calling_image_model",
        "media",
        "Image generation model",
        "line",
        nullable=True,
        empty_label="Provider default",
        group="Image generation",
        requires="function_calling",
        requires_values=(("function_calling_functions", "image"),),
    ),
    Field(
        "function_calling_image_preprompt",
        "media",
        "Image generation prompt prefix",
        "text",
        "Added to the start of the prompt for every image the bot generates, such as "
        "an art style.",
        overrides=OVERRIDE_SCOPES,
        nullable=True,
        empty_label="None",
        max_length=IMAGE_PREPROMPT_LIMIT,
        group="Image generation",
        requires="function_calling",
        requires_values=(("function_calling_functions", "image"),),
    ),
    Field(
        "scan_audio",
        "media",
        "Transcribe audio",
        "bool",
        "Turn audio attachments into text for the model.",
        group="Audio",
    ),
    Field(
        "scan_audio_provider",
        "media",
        "Audio provider",
        "choice",
        "Switching providers restores the last model used with that provider.",
        choices=_providers(STT_PROVIDERS),
        group="Audio",
        requires="scan_audio",
    ),
    Field(
        "scan_audio_model",
        "media",
        "Audio model",
        "line",
        nullable=True,
        empty_label="Provider default",
        group="Audio",
        requires="scan_audio",
    ),
    Field(
        "max_audio_duration",
        "media",
        "Maximum audio duration",
        "int",
        unit="seconds",
        minimum=1,
        group="Audio",
        requires="scan_audio",
    ),
    # Tools
    Field(
        "function_calling",
        "tools",
        "Allow tools",
        "bool",
        "Let the model search the web, add reactions, and more. "
        "The chat model must support tools.",
        group="Tools",
    ),
    Field(
        "function_calling_functions",
        "tools",
        "Selected tools",
        "tools",
        choices=tuple((key, label) for key, (label, _) in TOOL_GROUPS.items()),
        group="Tools",
        requires="function_calling",
    ),
    Field(
        "function_calling_tool_call_rounds",
        "tools",
        "Maximum tool rounds per response",
        "int",
        "How many times the model can use tools before it has to answer.",
        unit="rounds",
        minimum=1,
        group="Tools",
        requires="function_calling",
    ),
    Field(
        "mcp_enabled_servers",
        "tools",
        "MCP servers",
        "mcp",
        "Any user who can trigger the bot can use tools from enabled MCP servers.",
        group="Tools",
        requires="function_calling",
    ),
    Field(
        "function_calling_search_provider",
        "tools",
        "Search provider",
        "choice",
        choices=_providers((*SEARCH_PROVIDERS, SEARCH_NATIVE)),
        group="Web search",
        requires="function_calling",
        requires_values=(("function_calling_functions", "search"),),
    ),
    Field(
        "function_calling_search_endpoint",
        "tools",
        "SearXNG endpoint",
        "line",
        nullable=True,
        empty_label="Not set",
        group="Web search",
        requires="function_calling",
        requires_values=(
            ("function_calling_functions", "search"),
            ("function_calling_search_provider", SEARXNG),
        ),
    ),
    Field(
        "function_calling_search_max_results",
        "tools",
        "Maximum search results",
        "int",
        unit="results",
        minimum=1,
        group="Web search",
        requires="function_calling",
        requires_values=(("function_calling_functions", "search"),),
    ),
    Field(
        "function_calling_scrape_provider",
        "tools",
        "Web page provider",
        "choice",
        choices=_providers((*SCRAPE_PROVIDERS, SCRAPE_NATIVE)),
        group="Web pages",
        requires="function_calling",
        requires_values=(("function_calling_functions", "scrape"),),
    ),
    Field(
        "function_calling_voice_provider",
        "tools",
        "Voice provider",
        "choice",
        "Switching providers restores the last model and voice used with that "
        "provider.",
        choices=_providers(TTS_PROVIDERS),
        group="Voice",
        requires="function_calling",
        requires_values=(("function_calling_functions", "voice"),),
    ),
    Field(
        "function_calling_voice_model",
        "tools",
        "Voice model",
        "line",
        nullable=True,
        empty_label="Provider default",
        group="Voice",
        requires="function_calling",
        requires_values=(("function_calling_functions", "voice"),),
    ),
    Field(
        "function_calling_voice",
        "tools",
        "Voice name or ID",
        "line",
        nullable=True,
        empty_label="Provider default",
        group="Voice",
        requires="function_calling",
        requires_values=(("function_calling_functions", "voice"),),
    ),
    # Random messages
    Field(
        "random_messages_enabled",
        "random",
        "Send random messages",
        "bool",
        group="Random messages",
    ),
    Field(
        "random_messages_percent",
        "random",
        "Random message chance",
        "percent",
        "The bot checks this chance every 33 minutes.",
        unit="%",
        minimum=0,
        maximum=100,
        group="Random messages",
        requires="random_messages_enabled",
    ),
    Field(
        "random_messages_prompts",
        "random",
        "Topics",
        "texts",
        group="Random messages",
        requires="random_messages_enabled",
        access=ADMIN,
    ),
    # Response filters
    Field(
        "parameters",
        "context",
        "Custom model parameters",
        "json",
        "Extra options for the model's API, such as `temperature`, written as JSON.",
        nullable=True,
        empty_label="None",
        group="Advanced",
    ),
    Field(
        "weights",
        "context",
        "Word weights",
        "json",
        "Makes the model use a word more or less, from -100 to 100.",
        nullable=True,
        empty_label="None",
        group="Advanced",
        access=ADMIN,
    ),
    # Consent
    Field(
        "optin_by_default",
        "access",
        "Opt members in by default",
        "bool",
        "Members do not need to opt in first. They can still opt out.",
        group="Opt-in",
        access=ADMIN,
    ),
    Field(
        "optin_disable_embed",
        "access",
        "Ask members to opt in or out",
        "inverted_bool",
        "When members who have not chosen are chatting, the bot sometimes posts a "
        "message with Opt In and Opt Out buttons.",
        group="Opt-in",
        access=ADMIN,
    ),
    # Bot-wide
    Field(
        "custom_text_prompt",
        "bot",
        "Default prompt",
        "text",
        "Servers that do not set a prompt use this one.",
        scope=GLOBAL,
        nullable=True,
        empty_label="Built-in prompt",
    ),
    Field(
        "default_model",
        "bot",
        "Default chat model",
        "model",
        "Servers that do not set a chat model use this one.",
        scope=GLOBAL,
    ),
    Field(
        "decision_provider",
        "bot",
        "Decision provider",
        "choice",
        "Switching providers resets Decision model to the provider default.",
        scope=GLOBAL,
        nullable=True,
        empty_label="Same as chat endpoint",
        choices=_providers(DECISION_PROVIDERS),
        group="Decision model",
    ),
    Field(
        "decision_model",
        "bot",
        "Decision model",
        "line",
        scope=GLOBAL,
        nullable=True,
        empty_label="Provider default",
        group="Decision model",
    ),
    Field(
        "openai_endpoint_request_timeout",
        "bot",
        "Model request timeout",
        "int",
        scope=GLOBAL,
        unit="seconds",
        minimum=1,
        group="Limits",
    ),
    Field(
        "max_prompt_length",
        "bot",
        "Maximum prompt length for admins",
        "int",
        "This limit does not apply to bot owners.",
        scope=GLOBAL,
        unit="characters",
        minimum=1,
        group="Limits",
    ),
    Field(
        "max_random_prompt_length",
        "bot",
        "Maximum topic length for admins",
        "int",
        "This limit does not apply to bot owners.",
        scope=GLOBAL,
        unit="characters",
        minimum=1,
        group="Limits",
    ),
)


def find_field(scope: str, key: str) -> Field | None:
    """Return the field for *key* if it can be set at *scope*."""
    for item in FIELDS:
        if item.key == key and (item.scope == scope or scope in item.overrides):
            return item
    return None
