import logging
from pathlib import Path

import discord

from aiuser.dashboard.decorator import dashboard_page
from aiuser.dashboard.settings.permissions import command_access
from aiuser.utils.utilities import encode_text_to_tokens

TEMPLATE = Path(__file__).parent / "templates" / "memories.html"
READ = {"memory list", "memory show"}
ACTIONS = {"save": "memory add", "delete": "memory remove"}
log = logging.getLogger("red.bz_cogs.aiuser.memory")


@dashboard_page(
    name="memories",
    description="Search and manage saved memories for a server.",
    methods=("GET", "POST"),
)
async def memories_page(self, guild: discord.Guild, user: discord.User, **kwargs):
    access = READ.union(ACTIONS.values())
    if not await self.bot.is_owner(user):
        member = guild.get_member(user.id)
        access = await command_access(self, member, paths=access) if member else set()
    if not READ <= access:
        return {"status": 1, "error_title": "You cannot view this server’s memories."}
    if self.services is None:
        return {"status": 1, "error_title": "AIUser is still loading."}
    store = self.services.memories
    csrf = kwargs["csrf_token"][1]

    def reply(error):
        return {"status": 0, "data": {"error": error, "csrf": csrf}}

    try:
        if kwargs["method"] == "POST":
            if not kwargs["Form"]().validate():
                return reply("Session expired. Reload the page and try again.")
            form = kwargs["data"]["form"]
            action = form.get("action")
            if ACTIONS.get(action) not in access:
                return reply("You cannot perform this action.")
            raw_id = form.get("id", "")
            if raw_id and not (raw_id.isdecimal() and len(raw_id) <= 18):
                return reply("Invalid memory ID.")
            memory_id = int(raw_id) if raw_id else None
            if action == "delete":
                if not memory_id or not await store.delete(memory_id, guild.id):
                    return reply("Memory no longer exists. Reload the page.")
            else:
                name = form.get("name", "").strip()
                text = form.get("text", "").strip()
                if not name or not text:
                    return reply("Enter a name and memory text.")
                if await encode_text_to_tokens(text) > 500:
                    return reply("Shorten the memory to 500 tokens or fewer.")
                if not await store.save_memory(guild.id, memory_id, name, text):
                    return reply("Name already in use or memory no longer exists.")
            return reply(None)

        return {
            "status": 0,
            "web_content": {
                "source": TEMPLATE.read_text(encoding="utf-8"),
                "rows": await store.memory_details(guild.id),
                "editable": ACTIONS["save"] in access,
                "removable": ACTIONS["delete"] in access,
                "csrf": csrf,
            },
        }
    except Exception:
        log.exception("Dashboard memory request failed")
        if kwargs["method"] == "POST":
            return reply("Request failed. Reload to check the memory before retrying.")
        return {"status": 1, "error_title": "Could not load memories."}
