"""Repository for archived Discord messages and channel historical sync state."""

import datetime

from iris.config import log
from iris.db.base import BaseRepository
from iris.utils import to_naive_utc, utc_now


_INSERT_MESSAGE_SQL = """
    INSERT INTO messages (message_id, guild_id, channel_id, user_id, username, is_bot, content, attachments, timestamp)
    VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9)
    ON CONFLICT (message_id) DO NOTHING
"""


class ArchiveRepository(BaseRepository):
    async def get_sync_states_for_guild(self, guild_id: int) -> dict[int, dict]:
        async with self.pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT channel_id, oldest_message_id, is_completed FROM channel_sync_state WHERE guild_id = $1",
                guild_id,
            )
            return {
                r["channel_id"]: {"oldest_message_id": r["oldest_message_id"], "is_completed": bool(r["is_completed"])}
                for r in rows
            }

    async def get_sync_state(self, guild_id: int, channel_id: int) -> dict:
        async with self.pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT oldest_message_id, is_completed FROM channel_sync_state WHERE guild_id = $1 AND channel_id = $2",
                guild_id,
                channel_id,
            )
            if row:
                return {"oldest_message_id": row["oldest_message_id"], "is_completed": bool(row["is_completed"])}
            return {"oldest_message_id": None, "is_completed": False}

    async def update_sync_state(
        self, guild_id: int, channel_id: int, oldest_message_id: int | None, is_completed: bool
    ) -> None:
        async with self.pool.acquire() as conn:
            await conn.execute("""
                INSERT INTO channel_sync_state (guild_id, channel_id, oldest_message_id, is_completed)
                VALUES ($1, $2, $3, $4)
                ON CONFLICT(guild_id, channel_id) DO UPDATE SET
                    oldest_message_id = EXCLUDED.oldest_message_id,
                    is_completed = EXCLUDED.is_completed
            """, guild_id, channel_id, oldest_message_id, is_completed)

    async def insert_message(
        self,
        message_id: int,
        guild_id: int,
        channel_id: int,
        user_id: int,
        username: str,
        is_bot: bool,
        content: str,
        attachments: str,
        timestamp: datetime.datetime,
    ) -> None:
        ts = to_naive_utc(timestamp)
        async with self.pool.acquire() as conn:
            await conn.execute(
                _INSERT_MESSAGE_SQL,
                message_id, guild_id, channel_id, user_id, username, bool(is_bot), content, attachments, ts,
            )

    async def insert_messages_batch(self, records: list[tuple]) -> None:
        if not records:
            return
        normalized = [
            (mid, gid, cid, uid, uname, bool(is_bot), content, att, to_naive_utc(ts))
            for (mid, gid, cid, uid, uname, is_bot, content, att, ts) in records
        ]
        async with self.pool.acquire() as conn:
            await conn.executemany(_INSERT_MESSAGE_SQL, normalized)

    async def update_message_content(self, message_id: int, new_content: str) -> None:
        async with self.pool.acquire() as conn:
            await conn.execute("UPDATE messages SET content = $1 WHERE message_id = $2", new_content, message_id)

    async def get_and_update_message_content(
        self,
        message_id: int,
        new_content: str,
        allow_update=None,
    ) -> dict | None:
        """Fetch an archived message and update its content on a single pooled connection if changed."""
        async with self.pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT user_id, username, is_bot, content, attachments, timestamp FROM messages WHERE message_id = $1",
                message_id,
            )
            if not row:
                return None
            msg = {
                "user_id": row["user_id"],
                "username": row["username"],
                "is_bot": bool(row["is_bot"]),
                "content": row["content"],
                "attachments": row["attachments"],
                "timestamp": row["timestamp"],
            }
            if msg["content"] != new_content and (allow_update is None or allow_update(msg)):
                await conn.execute("UPDATE messages SET content = $1 WHERE message_id = $2", new_content, message_id)
            return msg

    async def get_message(self, message_id: int) -> dict | None:
        async with self.pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT user_id, username, is_bot, content, attachments, timestamp FROM messages WHERE message_id = $1",
                message_id,
            )
            if not row:
                return None
            return {
                "user_id": row["user_id"],
                "username": row["username"],
                "is_bot": bool(row["is_bot"]),
                "content": row["content"],
                "attachments": row["attachments"],
                "timestamp": row["timestamp"],
            }

    async def prune_database(self, retention_days: int | None = None) -> int:
        if not retention_days or retention_days <= 0:
            return 0
        cutoff_date = to_naive_utc(utc_now() - datetime.timedelta(days=retention_days))
        async with self.pool.acquire() as conn:
            res = await conn.execute("DELETE FROM messages WHERE timestamp < $1", cutoff_date)
            try:
                return int(res.split(" ")[1])
            except (IndexError, ValueError):
                log.warning(f"Unexpected DELETE status from prune_database: {res!r}")
                return 0

