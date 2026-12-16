"""Repository for membership join/leave and role assignment history logs."""

from iris.db.base import BaseRepository, require_positive_int
from iris.utils import to_naive_utc, utc_now


class HistoryRepository(BaseRepository):
    """Stores and queries guild membership and role change audit history."""

    async def log_membership_event(self, user_id: int, guild_id: int, action: str, timestamp=None) -> None:
        ts = to_naive_utc(timestamp or utc_now())
        async with self.pool.acquire() as conn:
            await conn.execute("""
                INSERT INTO membership_history (user_id, guild_id, action, timestamp)
                VALUES ($1, $2, $3, $4)
            """, user_id, guild_id, action, ts)

    async def get_membership_logs(self, guild_id: int, limit: int = 300):
        limit = require_positive_int(limit, "limit")
        async with self.pool.acquire() as conn:
            return await conn.fetch("""
                SELECT user_id, action, timestamp FROM membership_history
                WHERE guild_id = $1 ORDER BY timestamp DESC LIMIT $2
            """, guild_id, limit)

    async def log_role(self, user_id: int, guild_id: int, role_name: str, action: str = "ADDED", timestamp=None) -> None:
        ts = to_naive_utc(timestamp or utc_now())
        async with self.pool.acquire() as conn:
            await conn.execute("""
                INSERT INTO role_history (user_id, guild_id, role_name, action, timestamp)
                VALUES ($1, $2, $3, $4, $5)
            """, user_id, guild_id, role_name, action, ts)

    async def log_roles_batch(self, records: list[tuple[int, int, str, str]]) -> None:
        """Batch-insert (user_id, guild_id, role_name, action) role history rows."""
        if not records:
            return
        ts = to_naive_utc(utc_now())
        params = [(uid, gid, role_name, action, ts) for uid, gid, role_name, action in records]
        async with self.pool.acquire() as conn:
            await conn.executemany("""
                INSERT INTO role_history (user_id, guild_id, role_name, action, timestamp)
                VALUES ($1, $2, $3, $4, $5)
            """, params)

    async def get_role_history(self, guild_id: int, limit: int = 300):
        limit = require_positive_int(limit, "limit")
        async with self.pool.acquire() as conn:
            return await conn.fetch("""
                SELECT user_id, role_name, action, timestamp FROM role_history
                WHERE guild_id = $1 ORDER BY timestamp DESC LIMIT $2
            """, guild_id, limit)

