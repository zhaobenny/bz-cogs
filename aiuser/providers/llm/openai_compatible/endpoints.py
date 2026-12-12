from __future__ import annotations

from enum import Enum

import httpx

OPENAI_API_V1_URL = "https://api.openai.com/v1"
CUSTOM_ENDPOINT_TOKEN = "custom_aiuser_endpoint"


class CompatEndpointKind(str, Enum):
    OPENAI = "openai"
    OPENROUTER = "openrouter"
    CUSTOM = "custom"


def get_openai_compat_kind(endpoint: str | None) -> CompatEndpointKind:
    """for completion api endpoints"""

    if not endpoint:
        return CompatEndpointKind.OPENAI

    try:
        url = httpx.URL(endpoint)
    except httpx.InvalidURL:
        return CompatEndpointKind.CUSTOM
    if url.scheme == "https" and url.port is None and not url.userinfo:
        if url.host == "api.openai.com":
            return CompatEndpointKind.OPENAI
        if url.host == "openrouter.ai":
            return CompatEndpointKind.OPENROUTER

    return CompatEndpointKind.CUSTOM


def get_openai_compat_api_token_name(endpoint: str | None) -> str:
    kind = get_openai_compat_kind(endpoint)
    if kind is CompatEndpointKind.CUSTOM:
        return CUSTOM_ENDPOINT_TOKEN
    return kind.value


def is_openai_endpoint(endpoint: str | None) -> bool:
    return get_openai_compat_kind(endpoint) is CompatEndpointKind.OPENAI


def is_openrouter_endpoint(endpoint: str | None) -> bool:
    return get_openai_compat_kind(endpoint) is CompatEndpointKind.OPENROUTER
