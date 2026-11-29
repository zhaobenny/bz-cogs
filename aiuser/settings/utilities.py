from __future__ import annotations

import re
from difflib import SequenceMatcher
from enum import Enum, auto
from typing import TYPE_CHECKING

import discord
from redbot.core import commands
from redbot.core.utils.chat_formatting import pagify
from redbot.core.utils.views import ConfirmView

from aiuser.types.enums import MentionType
from aiuser.utils.prompt_metrics import (
    get_prompt_metrics_for_context,
)

if TYPE_CHECKING:
    from aiuser.core.services import AIUserServices


class ConfirmationOutcome(Enum):
    CONFIRMED = auto()
    DECLINED = auto()
    TIMED_OUT = auto()

    def __bool__(self):
        return self is ConfirmationOutcome.CONFIRMED


async def confirm_pending(
    ctx: commands.Context, embed: discord.Embed, timeout: float = 30.0
) -> tuple[ConfirmationOutcome, discord.Message]:
    """Ask for confirmation using Red's native button view.

    Returns the outcome and prompt message. On timeout or "no" the prompt is
    edited to "Cancelled."; on "yes" the caller edits it with the outcome.
    """
    view = ConfirmView(ctx.author, timeout=timeout, disable_buttons=True)
    confirm = await ctx.send(embed=embed, view=view)
    view.message = confirm
    await view.wait()

    if view.result is True:
        return ConfirmationOutcome.CONFIRMED, confirm
    outcome = (
        ConfirmationOutcome.DECLINED
        if view.result is False
        else ConfirmationOutcome.TIMED_OUT
    )
    if outcome is ConfirmationOutcome.TIMED_OUT:
        view.confirm_button.disabled = True
        view.dismiss_button.disabled = True
    try:
        await confirm.edit(
            embed=discord.Embed(title="Cancelled.", color=await ctx.embed_color()),
            view=view if outcome is ConfirmationOutcome.TIMED_OUT else None,
        )
    except discord.HTTPException:
        pass
    return outcome, confirm


def get_mention_type(mention) -> MentionType:
    if isinstance(mention, discord.Member):
        return MentionType.USER
    elif isinstance(mention, discord.Role):
        return MentionType.ROLE
    elif isinstance(
        mention,
        (
            discord.TextChannel,
            discord.VoiceChannel,
            discord.StageChannel,
            discord.ForumChannel,
        ),
    ):
        return MentionType.CHANNEL
    else:
        return MentionType.SERVER


def get_config_attribute(
    config, mention_type: MentionType, ctx: commands.Context, mention
):
    if mention_type == MentionType.SERVER:
        return config.guild(ctx.guild)
    elif mention_type == MentionType.USER:
        return config.member(mention)
    elif mention_type == MentionType.ROLE:
        return config.role(mention)
    elif mention_type == MentionType.CHANNEL:
        return config.channel(mention)


async def add_prompt_metrics_fields(
    embed: discord.Embed,
    services: AIUserServices,
    ctx: commands.Context,
    prompt: str,
) -> None:
    metrics = await get_prompt_metrics_for_context(ctx, services, prompt)
    embed.add_field(name="Tokens", value=metrics.token_label)
    if metrics.cost_per_1k_label:
        embed.add_field(
            name="Estimated Cost / 1K uses",
            value=metrics.cost_per_1k_label,
        )


def _query_match_score(choice: str, query: str, query_parts: list[str]) -> tuple:
    normalized = choice.casefold()
    parts = [part for part in re.split(r"[/\-_\s]+", normalized) if part]
    ratio = SequenceMatcher(None, query, normalized).ratio()
    windows = (
        normalized[index : index + len(query)]
        for index in range(max(len(normalized) - len(query) + 1, 1))
    )
    partial_ratio = max(
        (SequenceMatcher(None, query, window).ratio() for window in windows),
        default=0,
    )
    token_hits = sum(
        1 for query_part in query_parts if any(query_part in part for part in parts)
    )
    startswith = normalized.startswith(query)
    contains = query in normalized
    return (startswith, contains, token_hits, partial_ratio, ratio)


def rank_choices_for_query(choices: list, query: str) -> list:
    query = (query or "").casefold().strip()
    if not query:
        return choices

    query_parts = [part for part in re.split(r"[/\-_\s]+", query) if part]
    return sorted(
        choices,
        key=lambda choice: _query_match_score(choice, query, query_parts),
        reverse=True,
    )


def filter_choices_for_query(choices: list[str], query: str) -> list[str]:
    normalized_query = (query or "").casefold().strip()
    if not normalized_query:
        return list(choices)

    query_parts = [part for part in re.split(r"[/\-_\s]+", normalized_query) if part]
    matches = [
        choice
        for choice in choices
        if normalized_query in choice.casefold()
        or (query_parts and all(part in choice.casefold() for part in query_parts))
    ]
    return rank_choices_for_query(matches, normalized_query)


def closest_choices_for_query(
    choices: list[str],
    query: str,
    *,
    limit: int = 8,
    min_score: float = 0.6,
) -> list[str]:
    normalized_query = (query or "").casefold().strip()
    if not normalized_query or not choices:
        return []

    query_parts = [part for part in re.split(r"[/\-_\s]+", normalized_query) if part]
    scored = []
    for choice in choices:
        score = _query_match_score(choice, normalized_query, query_parts)
        partial_ratio, ratio = score[3], score[4]
        if score[0] or score[1] or max(partial_ratio, ratio) >= min_score:
            scored.append((score, choice))
    scored.sort(key=lambda item: item[0], reverse=True)
    return [choice for _, choice in scored[:limit]]


def set_page_footers(pages: list[discord.Embed]) -> None:
    for index, page in enumerate(pages, start=1):
        footer = page.footer.text or ""
        suffix = f"Page {index} of {len(pages)}"
        page.set_footer(text=f"{footer} | {suffix}" if footer else suffix)


async def build_prompt_pages(
    ctx: commands.Context,
    services,
    title: str,
    prompt: str,
    *,
    include_metrics: bool = True,
) -> list[discord.Embed]:
    prompt_pages = list(pagify(prompt, page_length=3900)) or [prompt or " "]
    pages = [
        discord.Embed(
            title=title,
            description=prompt_page,
            color=await ctx.embed_color(),
        )
        for prompt_page in prompt_pages
    ]
    if include_metrics:
        await add_prompt_metrics_fields(pages[0], services, ctx, prompt)
    return pages
