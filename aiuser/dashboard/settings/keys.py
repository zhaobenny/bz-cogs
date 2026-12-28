"""Finds which API keys are missing, so the settings page can say so early."""

from __future__ import annotations

from typing import TYPE_CHECKING

import httpx

from aiuser.functions.scrape.providers import FIRECRAWL
from aiuser.functions.search.providers import PROVIDER_KEY_SERVICES
from aiuser.providers.decision import DECISION_PROVIDERS
from aiuser.providers.llm.codex.chatgpt import CODEX_ENDPOINT_MODE
from aiuser.providers.llm.codex.chatgpt import load as load_chatgpt
from aiuser.providers.llm.openai_compatible.endpoints import (
    CompatEndpointKind,
    get_openai_compat_api_token_name,
    get_openai_compat_kind,
)
from aiuser.providers.speech.stt import PROVIDERS as STT_PROVIDERS
from aiuser.providers.speech.tts import PROVIDERS as TTS_PROVIDERS
from aiuser.settings.functions.status import format_provider_name
from aiuser.settings.owner import BUILTIN_ENDPOINTS

if TYPE_CHECKING:
    from redbot.core.bot import Red

# Services that use something other than one ``api_key``
KEY_NAMES = {
    "wolfram_alpha": ("app_id",),
    "modal": ("token_id", "token_secret"),
}

# setting -> its option -> the service whose key that option needs
KEY_SERVICES: dict[str, dict[str, str]] = {
    "scan_audio_provider": {name: name for name in STT_PROVIDERS},
    "function_calling_voice_provider": {name: name for name in TTS_PROVIDERS},
    "function_calling_search_provider": dict(PROVIDER_KEY_SERVICES),
    "function_calling_scrape_provider": {FIRECRAWL: FIRECRAWL},
    "function_calling_functions": {
        "wolfram_alpha": "wolfram_alpha",
        "code_runner": "modal",
    },
    "decision_provider": {name: name for name in DECISION_PROVIDERS},
}


async def has_key(bot: Red, service: str) -> bool:
    tokens = await bot.get_shared_api_tokens(service)
    return all(tokens.get(name) for name in KEY_NAMES.get(service, ("api_key",)))


async def missing_key_message(bot: Red, prefix: str, service: str) -> str | None:
    """Say how to add the API key for *service*, or return None if it is set."""
    key_names = KEY_NAMES.get(service, ("api_key",))
    if await has_key(bot, service):
        return None
    # Without a value, the command opens a private form, so no key is posted in chat
    names = " and ".join(f"`{name} <value>`" for name in key_names)
    label = format_provider_name(service)
    return (
        f"needs an API key for {label}. Run `{prefix}set api {service}` in Discord, "
        f"click its button and enter {names} in the private form."
    )


async def missing_keys(bot: Red, prefix: str) -> dict[str, dict[str, str]]:
    """Return the message for each option in KEY_SERVICES that has no API key."""
    services = {name for options in KEY_SERVICES.values() for name in options.values()}
    messages = {
        service: await missing_key_message(bot, prefix, service) for service in services
    }
    return {
        setting: {
            option: messages[service]
            for option, service in options.items()
            if messages[service]
        }
        for setting, options in KEY_SERVICES.items()
    }


async def chat_provider_status(bot: Red, endpoint: str | None) -> dict:
    """Keep endpoint paths, credentials and query strings out of the snapshot."""
    try:
        saved = await load_chatgpt(bot)
    except (ValueError, TypeError):
        saved = {}
    signed_in = bool(
        isinstance(saved, dict) and saved.get("client_id") and saved.get("refresh")
    )
    if endpoint == CODEX_ENDPOINT_MODE:
        return {"id": "chatgpt", "signed_in": signed_in, "configured": signed_in}

    current = next(
        (key for key, url in BUILTIN_ENDPOINTS.items() if url == endpoint), "custom"
    )
    if current == "custom":
        try:
            host = httpx.URL(endpoint).host
        except (httpx.InvalidURL, ValueError):
            host = ""
        return {
            "id": current,
            "host": host,
            "signed_in": signed_in,
            "service": get_openai_compat_api_token_name(endpoint),
        }
    service = get_openai_compat_api_token_name(endpoint)
    return {
        "id": current,
        "signed_in": signed_in,
        "service": service,
        "configured": await has_key(bot, service),
        "optional": get_openai_compat_kind(endpoint) is CompatEndpointKind.CUSTOM,
    }
