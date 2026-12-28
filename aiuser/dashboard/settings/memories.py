import logging

import discord

from aiuser.dashboard.settings.permissions import can_read_memories
from aiuser.dashboard.settings.schema import OWNER
from aiuser.dashboard.settings.snapshot import channel_name
from aiuser.utils.utilities import encode_text_to_tokens

log = logging.getLogger("red.bz_cogs.aiuser.memory")


def _find_channel_name(guild, viewer, channel_id):
    channel = guild.get_channel_or_thread(channel_id)
    # Discord gives no permissions for a thread without its parent channel
    if channel is None or getattr(channel, "parent", channel) is None:
        return None
    people = [person for person in (guild.me, viewer) if person]
    if not all(channel.permissions_for(person).view_channel for person in people):
        return None
    # Its parent channel does not tell who is in a private thread
    if (
        viewer
        and channel.type is discord.ChannelType.private_thread
        and not channel.permissions_for(viewer).manage_threads
    ):
        return None
    return channel_name(channel)


def _with_names(rows, guild, viewer):
    """Add the names of members and channels, without channels *viewer* cannot see."""
    for row in rows:
        user, channel = row["user"] or "", row["channel"] or ""
        member = guild.get_member(int(user)) if user.isdecimal() else None
        row["user_name"] = member.display_name if member else None
        row["channel_name"] = (
            _find_channel_name(guild, viewer, int(channel))
            if channel.isdecimal()
            else None
        )
    return rows


async def manage_memories(store, guild, access, viewer, form):
    if not can_read_memories(access):
        return {"forbidden": True}
    editable = OWNER in access or "memory add" in access
    removable = OWNER in access or "memory remove" in access
    action = form.get("operation")
    raw_id = form.get("id", "")
    if raw_id and not (raw_id.isdecimal() and len(raw_id) <= 18):
        return {"error": "Invalid memory ID."}
    memory_id = int(raw_id) if raw_id else None
    try:
        if action == "delete" and removable and memory_id:
            if not await store.delete(memory_id, guild.id):
                return {"error": "This memory no longer exists."}
        elif action == "save" and editable:
            name = form.get("name", "").strip()
            text = form.get("text", "").replace("\r\n", "\n").strip()
            if not name or not text:
                return {"error": "Enter a name and text for the memory."}
            if await encode_text_to_tokens(text) > 500:
                return {
                    "error": "Shorten the memory to 500 tokens or fewer.",
                    "field": "text",
                }
            if not await store.save_memory(guild.id, memory_id, name, text):
                if memory_id and not await store.fetch_by_id(memory_id, guild.id):
                    return {"error": "This memory no longer exists."}
                return {"error": "This name is already in use.", "field": "name"}
        elif action != "list":
            return {"forbidden": True}
        return {
            "rows": _with_names(await store.memory_details(guild.id), guild, viewer),
            "editable": editable,
            "removable": removable,
        }
    except Exception:
        log.exception("Dashboard memory request failed")
        if action == "list":
            return {"error": "Could not load memories."}
        return {"error": "Could not update the memory. Check the bot logs."}
