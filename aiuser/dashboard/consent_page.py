import pathlib

import discord

from aiuser.dashboard.decorator import dashboard_page
from aiuser.providers.llm.codex.chatgpt import is_codex_endpoint_mode
from aiuser.providers.llm.openai_compatible.endpoints import (
    is_openai_endpoint,
    is_openrouter_endpoint,
)
from aiuser.types.abc import MixinMeta

TEMPLATES_PATH = pathlib.Path(__file__).parent / "templates"


async def _provider_name(cog: MixinMeta) -> str:
    """Return the name of a well-known AI provider, or "" for any other endpoint.

    Any member can open the page, so it must not reveal a private endpoint.
    """
    endpoint = await cog.config.custom_openai_endpoint()
    if await is_codex_endpoint_mode(cog.config) or is_openai_endpoint(endpoint):
        return "OpenAI"
    return "OpenRouter" if is_openrouter_endpoint(endpoint) else ""


@dashboard_page(
    name="data_usage_consent",
    description="Choose if the bot can use your messages.",
    methods=("GET", "POST"),
)
async def opt_consent(self: MixinMeta, user: discord.User, **kwargs):
    if self.services is None:
        return {
            "status": 1,
            "error_title": "AIUser is still loading. Try again shortly.",
        }
    consent = self.services.consent

    # Every reply carries a new token because they expire after an hour
    csrf = kwargs["csrf_token"][1]
    if kwargs["method"] == "POST":
        saved = kwargs["Form"]().validate()
        if saved:
            choice = kwargs["data"]["form"].get("choice")
            if choice == "in":
                await consent.opt_in(user.id)
            elif choice == "out":
                await consent.opt_out(user.id)
            else:
                saved = False
        return {"status": 0, "data": {"saved": saved, "csrf": csrf}}

    choice = ""
    if consent.is_opted_in(user.id):
        choice = "in"
    elif consent.is_opted_out(user.id):
        choice = "out"
    return {
        "status": 0,
        "web_content": {
            "source": (TEMPLATES_PATH / "consent_page.html").read_text(
                encoding="utf-8"
            ),
            "choice": choice,
            "provider": await _provider_name(self),
            "csrf": csrf,
        },
    }
