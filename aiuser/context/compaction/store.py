from __future__ import annotations

from pathlib import Path

import aiosqlite

from aiuser.config.constants import COMPACTION_DB_NAME
from aiuser.context.compaction.schema import ensure_compaction_db


class CompactionStore:
    def __init__(self, cog_data_path: str | Path):
        self.cog_data_path = Path(cog_data_path)
        self.db_path = self.cog_data_path / COMPACTION_DB_NAME

    async def get_checkpoint(
        self, guild_id: int, channel_id: int
    ) -> tuple[str | None, int | None]:
        """Fetch the summary and last compacted message ID from the same row."""
        await ensure_compaction_db(str(self.db_path))

        async with aiosqlite.connect(self.db_path) as conn:
            cursor = await conn.execute(
                """
                SELECT summary, last_compacted_message_id
                FROM compacted_messages
                WHERE guild_id = ? AND channel_id = ?
                """,
                (guild_id, channel_id),
            )
            row = await cursor.fetchone()
            return (row[0], row[1]) if row else (None, None)

    async def get_summary(self, guild_id: int, channel_id: int) -> str | None:
        """Fetch the current compacted summary for a channel."""
        summary, _ = await self.get_checkpoint(guild_id, channel_id)
        return summary

    async def get_last_compacted_message_id(
        self, guild_id: int, channel_id: int
    ) -> int | None:
        """Fetch the last compacted message ID for a channel."""
        _, last_compacted_id = await self.get_checkpoint(guild_id, channel_id)
        return last_compacted_id

    async def upsert_summary(
        self,
        guild_id: int,
        channel_id: int,
        summary: str,
        last_compacted_message_id: int | None = None,
    ):
        """Update or insert the compacted summary for a channel."""
        await ensure_compaction_db(str(self.db_path))

        async with aiosqlite.connect(self.db_path) as conn:
            await conn.execute(
                """
                INSERT INTO compacted_messages (guild_id, channel_id, summary, last_compacted_message_id)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(guild_id, channel_id) DO UPDATE SET
                    summary = excluded.summary,
                    last_compacted_message_id = excluded.last_compacted_message_id
                """,
                (guild_id, channel_id, summary, last_compacted_message_id),
            )
            await conn.commit()

    async def delete_summary(self, guild_id: int, channel_id: int):
        await ensure_compaction_db(str(self.db_path))

        async with aiosqlite.connect(self.db_path) as conn:
            await conn.execute(
                "DELETE FROM compacted_messages WHERE guild_id = ? AND channel_id = ?",
                (guild_id, channel_id),
            )
            await conn.commit()
