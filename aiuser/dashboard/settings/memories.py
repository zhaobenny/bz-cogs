import logging

from aiuser.dashboard.settings.schema import OWNER
from aiuser.utils.utilities import encode_text_to_tokens

log = logging.getLogger("red.bz_cogs.aiuser.memory")


def can_read_memories(access):
    return OWNER in access or {"memory list", "memory show"} <= access


async def manage_memories(store, guild_id, access, form):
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
            if not await store.delete(memory_id, guild_id):
                return {"error": "That memory no longer exists. Reload the page."}
        elif action == "save" and editable:
            name = form.get("name", "").strip()
            text = form.get("text", "").strip()
            if not name or not text:
                return {"error": "Enter a name and text for the memory."}
            if await encode_text_to_tokens(text) > 500:
                return {"error": "Shorten the memory to 500 tokens or fewer."}
            if not await store.save_memory(guild_id, memory_id, name, text):
                return {
                    "error": "That name is already in use, or the memory no longer exists."
                }
        elif action != "list":
            return {"forbidden": True}
        return {
            "rows": await store.memory_details(guild_id),
            "editable": editable,
            "removable": removable,
        }
    except Exception:
        log.exception("Dashboard memory request failed")
        return {"error": "Could not update memories. Reload the page and try again."}
