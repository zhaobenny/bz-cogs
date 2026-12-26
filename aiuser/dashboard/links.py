from __future__ import annotations

import asyncio
import ipaddress
import logging
from collections.abc import Collection, Mapping, Sequence
from urllib.parse import quote, urlsplit

import discord

logger = logging.getLogger("red.bz_cogs.aiuser")

SERVER_SETTINGS_PAGE = "server_settings"
_CALLBACK_SUFFIX = "/callback"
_MAX_BUTTON_URL_LENGTH = 512


def _is_non_string_collection(value: object) -> bool:
    return isinstance(value, Collection) and not isinstance(value, (str, bytes))


def _is_dashboard_connected(bot, dashboard_cog) -> bool:
    app = getattr(dashboard_cog, "app", None)
    if app is not None:
        server_thread = getattr(app, "server_thread", None)
        return bool(
            getattr(app, "running", False)
            and server_thread is not None
            and callable(getattr(server_thread, "is_alive", None))
            and server_thread.is_alive()
        )
    rpc = getattr(bot, "rpc", None)
    if not getattr(rpc, "_started", False):
        return False
    clients = getattr(getattr(rpc, "_rpc", None), "clients", None)
    if not isinstance(clients, Sequence) or isinstance(clients, (str, bytes)):
        return False
    return any(
        not getattr(getattr(client, "ws", None), "closed", True) for client in clients
    )


def _has_usable_page(bot, cog, dashboard_cog, page_name: str) -> bool:
    cog_name = getattr(cog, "qualified_name", None)
    if (
        not isinstance(cog_name, str)
        or not cog_name
        or bot.get_cog(cog_name) is not cog
    ):
        return False
    handler = getattr(
        getattr(dashboard_cog, "rpc", None), "third_parties_handler", None
    )
    third_parties = getattr(handler, "third_parties", None)
    third_parties_cogs = getattr(handler, "third_parties_cogs", None)
    if (
        not isinstance(third_parties, Mapping)
        or not isinstance(third_parties_cogs, Mapping)
        or third_parties_cogs.get(cog_name) is not cog
    ):
        return False
    pages = third_parties.get(cog_name)
    if not isinstance(pages, Mapping):
        return False
    entry = pages.get(page_name)
    if (
        not isinstance(entry, (tuple, list))
        or len(entry) != 2
        or not callable(entry[0])
        or not isinstance(entry[1], Mapping)
    ):
        return False
    params = entry[1]
    methods = params.get("methods")
    context_ids = params.get("context_ids")
    if not _is_non_string_collection(methods) or not _is_non_string_collection(
        context_ids
    ):
        return False
    return (
        "GET" in methods
        and "guild_id" in context_ids
        and set(context_ids).issubset({"user_id", "guild_id"})
        and not params.get("required_kwargs")
        and not params.get("hidden")
    )


def _extract_reliable_base_url(redirect_uri: str, reported_url: str) -> str | None:
    if (
        not redirect_uri
        or any(ch.isspace() or ord(ch) < 32 for ch in redirect_uri)
        or not redirect_uri.endswith(_CALLBACK_SUFFIX)
    ):
        return None
    base_url = redirect_uri[: -len(_CALLBACK_SUFFIX)]
    if not base_url or base_url.endswith("/") or reported_url != base_url:
        return None
    try:
        parsed = urlsplit(base_url)
        _ = parsed.port
    except ValueError:
        return None
    if (
        parsed.scheme not in ("http", "https")
        or not parsed.netloc
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
    ):
        return None
    try:
        ip = ipaddress.ip_address(parsed.hostname)
    except ValueError:
        ip = None
    if parsed.hostname == "localhost" or (
        ip is not None and (ip.is_unspecified or ip.is_loopback)
    ):
        return None
    return base_url


async def get_server_settings_url(cog, guild: discord.Guild | None) -> str | None:
    """Return this guild's AIUser dashboard page URL if ready and reliable."""
    try:
        if guild is None or getattr(cog, "services", None) is None:
            return None
        bot = getattr(cog, "bot", None)
        if bot is None or bot.get_guild(guild.id) is None:
            return None

        dashboard_cog = bot.get_cog("Dashboard")
        if dashboard_cog is None or not _is_dashboard_connected(bot, dashboard_cog):
            return None

        dashboard_url = getattr(bot, "dashboard_url", None)
        if (
            not isinstance(dashboard_url, (tuple, list))
            or len(dashboard_url) != 2
            or not isinstance(dashboard_url[0], str)
            or not dashboard_url[0]
            or not dashboard_url[1]
        ):
            return None

        if not _has_usable_page(bot, cog, dashboard_cog, SERVER_SETTINGS_PAGE):
            return None

        webserver_group = getattr(
            getattr(dashboard_cog, "config", None), "webserver", None
        )
        if not callable(webserver_group):
            return None
        webserver = await asyncio.wait_for(webserver_group(), timeout=0.5)
        if not isinstance(webserver, Mapping):
            return None

        cog_name = cog.qualified_name
        disabled = webserver.get("disabled_third_parties")
        if disabled is not None and (
            not _is_non_string_collection(disabled) or cog_name in disabled
        ):
            return None

        core = webserver.get("core")
        if not isinstance(core, Mapping):
            return None
        secret = core.get("secret")
        if not isinstance(secret, str) or not secret.strip():
            return None
        redirect_uri = core.get("redirect_uri")
        if not isinstance(redirect_uri, str):
            return None

        base_url = _extract_reliable_base_url(redirect_uri, dashboard_url[0])
        if base_url is None:
            return None

        url = (
            f"{base_url}/dashboard/{guild.id}"
            f"/third-party/{quote(cog_name, safe='')}/{quote(SERVER_SETTINGS_PAGE, safe='')}"
        )
        if len(url) > _MAX_BUTTON_URL_LENGTH:
            return None
        return url
    except Exception:
        logger.debug("Could not resolve AIUser dashboard URL", exc_info=True)
        return None
