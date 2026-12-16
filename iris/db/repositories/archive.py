"""Repository for archived Discord messages and channel historical sync state."""

import datetime

from iris.db.base import BaseRepository
from iris.utils import to_naive_utc, utc_now

_PRUNE_BATCH_SIZE = 10000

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
                message_id, guild_id, channel_id, user_id, username, is_bot, content, attachments, ts,
            )
        self._notify_domain_mutated("archive", guild_id)

    async def insert_messages_batch(self, records: list[tuple]) -> None:
        if not records:
            return
        mids = [r[0] for r in records]
        gids = [r[1] for r in records]
        cids = [r[2] for r in records]
        uids = [r[3] for r in records]
        unames = [r[4] for r in records]
        is_bots = [bool(r[5]) for r in records]
        contents = [r[6] for r in records]
        atts = [r[7] for r in records]
        timestamps = [to_naive_utc(r[8]) for r in records]
        async with self.pool.acquire() as conn:
            await conn.execute("""
                INSERT INTO messages (message_id, guild_id, channel_id, user_id, username, is_bot, content, attachments, timestamp)
                SELECT * FROM UNNEST(
                    $1::bigint[], $2::bigint[], $3::bigint[], $4::bigint[],
                    $5::text[], $6::boolean[], $7::text[], $8::text[], $9::timestamp[]
                )
                ON CONFLICT (message_id) DO NOTHING
            """, mids, gids, cids, uids, unames, is_bots, contents, atts, timestamps)
        for gid in set(gids):
            self._notify_domain_mutated("archive", gid)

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

    async def get_messages_batch(self, message_ids: list[int]) -> dict[int, dict]:
        """Fetch multiple archived messages in a single query keyed by message_id."""
        if not message_ids:
            return {}
        async with self.pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT message_id, user_id, username, is_bot, content, attachments, timestamp "
                "FROM messages WHERE message_id = ANY($1::bigint[])",
                list(message_ids),
            )
            return {
                int(r["message_id"]): {
                    "user_id": r["user_id"],
                    "username": r["username"],
                    "is_bot": bool(r["is_bot"]),
                    "content": r["content"],
                    "attachments": r["attachments"],
                    "timestamp": r["timestamp"],
                }
                for r in rows
            }

    async def prune_database(self, retention_days: int | None = None) -> int:
        if retention_days is None:
            return 0
        if isinstance(retention_days, bool) or not isinstance(retention_days, int) or retention_days < 0:
            raise ValueError(f"retention_days must be a non-negative integer, got {retention_days!r}")
        if retention_days == 0:
            return 0
        cutoff_date = to_naive_utc(utc_now() - datetime.timedelta(days=retention_days))
        total_deleted = 0
        async with self.pool.acquire() as conn:
            while True:
                res = await conn.execute(
                    "DELETE FROM messages WHERE ctid IN (SELECT ctid FROM messages WHERE timestamp < $1 LIMIT $2)",
                    cutoff_date,
                    _PRUNE_BATCH_SIZE,
                )
                try:
                    batch_deleted = int(res.split(" ")[1])
                except (IndexError, ValueError, AttributeError) as e:
                    if total_deleted > 0:
                        self._notify_domain_mutated("archive", 0)
                    raise RuntimeError(f"Unexpected DELETE status from prune_database: {res!r}") from e
                total_deleted += batch_deleted
                if batch_deleted < _PRUNE_BATCH_SIZE:
                    if total_deleted > 0:
                        self._notify_domain_mutated("archive", 0)
                    return total_deleted

