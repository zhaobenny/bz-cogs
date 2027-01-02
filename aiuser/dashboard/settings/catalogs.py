"""Optional model suggestions for dashboard fields that accept arbitrary IDs."""

from __future__ import annotations

import logging

import discord
import httpx

from aiuser.config.constants import OPENROUTER_API_V1_URL
from aiuser.config.defaults import DEFAULT_STT_PROVIDER
from aiuser.config.model_info import get_model_popularity_rank
from aiuser.functions.imagerequest.providers.factory import detect_image_provider
from aiuser.providers.decision import DECISION_PROVIDERS, get_decision_provider_name
from aiuser.providers.llm.codex.chatgpt import CODEX_ENDPOINT_MODE
from aiuser.providers.llm.openai_compatible.endpoints import OPENAI_API_V1_URL
from aiuser.types.abc import MixinMeta

logger = logging.getLogger(__name__)

AUDIO = "scan_audio_model"
VOICE = "function_calling_voice_model"
IMAGE = "function_calling_image_model"
DECISION = "decision_model"

ROUTER_PATHS = {
    AUDIO: "audio/transcriptions/models",
    VOICE: "audio/speech/models",
    IMAGE: "models?output_modalities=image&sort=most-popular",
    DECISION: "models?output_modalities=decisions&sort=most-popular",
}


def _openai_match(field: str, model: str) -> bool:
    # OpenAI lists IDs without endpoint capabilities. Keep these hints optional.
    if field == AUDIO:
        return "transcribe" in model or model.startswith("whisper")
    if field == VOICE:
        return "tts" in model
    if field == IMAGE:
        return "image" in model or model.startswith("dall-e")
    return False


async def suggestions(
    cog: MixinMeta, guild: discord.Guild | None, field: str, provider: str
) -> list[str]:
    try:
        if guild is None:
            if field != DECISION:
                return []
            provider = (
                get_decision_provider_name(
                    provider, await cog.config.custom_openai_endpoint()
                )
                or ""
            )
            # OpenAI Decisions supports only its default model. The general
            # /models catalog includes incompatible chat models.
            if provider == "openai":
                return [DECISION_PROVIDERS[provider].default_model]
            if provider not in ("openrouter", "typesafe"):
                return []
        elif field == IMAGE:
            endpoint = await cog.config.guild(
                guild
            ).function_calling_image_custom_endpoint()
            endpoint = endpoint or await cog.config.custom_openai_endpoint()
            provider = detect_image_provider(
                None if endpoint == CODEX_ENDPOINT_MODE else endpoint
            )
        elif field == AUDIO:
            provider = provider or DEFAULT_STT_PROVIDER
        elif field != VOICE:
            return []

        # Only query fixed provider URLs, never a user-supplied endpoint.
        async with httpx.AsyncClient(timeout=5) as client:
            if provider == "openrouter" and field in ROUTER_PATHS:
                response = await client.get(OPENROUTER_API_V1_URL + ROUTER_PATHS[field])
                response.raise_for_status()
                models = [item["id"] for item in response.json()["data"]]
            elif provider == "typesafe" and field == DECISION:
                key = (await cog.bot.get_shared_api_tokens(provider)).get("api_key")
                if not key:
                    return []
                response = await client.get(
                    "https://api.typesafe.ai/v1/models",
                    headers={"Authorization": f"Bearer {key}"},
                )
                response.raise_for_status()
                models = [item["name"] for item in response.json()["models"]]
            elif provider == "elevenlab" and field == VOICE:
                key = (await cog.bot.get_shared_api_tokens(provider)).get("api_key")
                if not key:
                    return []
                response = await client.get(
                    "https://api.elevenlabs.io/v1/models", headers={"xi-api-key": key}
                )
                response.raise_for_status()
                models = [
                    item["model_id"]
                    for item in response.json()
                    if item.get("can_do_text_to_speech")
                ]
            elif provider == "openai":
                key = (await cog.bot.get_shared_api_tokens(provider)).get("api_key")
                if not key:
                    return []
                response = await client.get(
                    f"{OPENAI_API_V1_URL}/models",
                    headers={"Authorization": f"Bearer {key}"},
                )
                response.raise_for_status()
                models = [
                    item["id"]
                    for item in response.json()["data"]
                    if _openai_match(field, item["id"])
                ]
            else:
                return []
        unique = dict.fromkeys(
            model for model in models if isinstance(model, str) and model
        )
        if field in (IMAGE, DECISION) and provider in ("openrouter", "typesafe"):
            # Keep OpenRouter popularity order and TypeSafe account order.
            return list(unique)

        # Speech endpoints lack a popularity sort. Use the same cached ranks
        # as chat for matching IDs, with unranked models last alphabetically.
        def sort_key(model: str) -> tuple[float, str]:
            rank = get_model_popularity_rank(model)
            return (rank if rank is not None else float("inf"), model)

        return sorted(unique, key=sort_key)
    except (httpx.HTTPError, ValueError, KeyError, TypeError, AttributeError):
        logger.debug("Model suggestions unavailable for %s", field, exc_info=True)
        return []
