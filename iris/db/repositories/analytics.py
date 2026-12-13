"""Repository for server analytics charts and administrative resets."""

import datetime

from iris.db.base import BaseRepository
from iris.utils import to_naive_utc, utc_now


class AnalyticsRepository(BaseRepository):
    @staticmethod
    def _cutoff(days: int | None) -> datetime.datetime | None:
        return to_naive_utc(utc_now() - datetime.timedelta(days=days)) if days else None

    async def _clear_tables(self, tables: tuple[str, ...] | list[str], guild_id: int | None = None) -> None:
        async with self.pool.acquire() as conn:
            async with conn.transaction():
                for table in tables:
                    if guild_id is not None:
                        await conn.execute(f"DELETE FROM {table} WHERE guild_id = $1", guild_id)
                    else:
                        await conn.execute(f"DELETE FROM {table}")

    async def get_peak_activity_raw(self, guild_id: int, days: int | None = None) -> list[list]:
        cutoff = self._cutoff(days)
        async with self.pool.acquire() as conn:
            rows = await conn.fetch("""
                SELECT EXTRACT(DOW FROM timestamp) as day, EXTRACT(HOUR FROM timestamp) as hour, COUNT(*) as count
                FROM messages
                WHERE guild_id = $1 AND ($2::timestamp IS NULL OR timestamp >= $2)
                GROUP BY day, hour
            """, guild_id, cutoff)
            return [[r["day"], r["hour"], r["count"]] for r in rows]

    async def get_voice_usage_raw(self, guild_id: int, days: int | None = None) -> list[list]:
        cutoff = self._cutoff(days)
        async with self.pool.acquire() as conn:
            rows = await conn.fetch("""
                SELECT channel_id, SUM(duration_minutes) as minutes
                FROM voice_sessions
                WHERE guild_id = $1 AND ($2::timestamp IS NULL OR start_time >= $2)
                GROUP BY channel_id ORDER BY minutes DESC LIMIT 10
            """, guild_id, cutoff)
            return [[r["channel_id"], r["minutes"]] for r in rows]

    async def get_top_average_voice_duration(self, guild_id: int, days: int | None = None) -> list[list]:
        cutoff = self._cutoff(days)
        async with self.pool.acquire() as conn:
            rows = await conn.fetch("""
                SELECT user_id, AVG(duration_minutes) as avg_mins
                FROM voice_sessions
                WHERE guild_id = $1 AND ($2::timestamp IS NULL OR start_time >= $2)
                GROUP BY user_id ORDER BY avg_mins DESC LIMIT 10
            """, guild_id, cutoff)
            return [[r["user_id"], r["avg_mins"]] for r in rows]

    async def get_channel_activity_raw(self, guild_id: int, days: int | None = None) -> list[list]:
        cutoff = self._cutoff(days)
        async with self.pool.acquire() as conn:
            rows = await conn.fetch("""
                SELECT channel_id, COUNT(*) as total
                FROM messages
                WHERE guild_id = $1 AND ($2::timestamp IS NULL OR timestamp >= $2)
                GROUP BY channel_id ORDER BY total DESC LIMIT 10
            """, guild_id, cutoff)
            return [[r["channel_id"], r["total"]] for r in rows]

    async def reset_database(self, guild_id: int | None = None) -> None:
        tables = (
            "user_activity", "daily_stats", "daily_game_stats", "role_history",
            "game_activity", "voice_sessions", "reaction_history", "membership_history",
            "active_voice_sessions", "active_game_sessions", "elite_history", "voice_overlaps",
        )
        await self._clear_tables(tables, guild_id)

    async def reset_tracked_games(self, guild_id: int | None = None) -> None:
        tables = ("tracked_games", "game_activity", "daily_game_stats", "active_game_sessions")
        await self._clear_tables(tables, guild_id)

    async def reset_elite_history_data(self, guild_id: int | None = None) -> None:
        await self._clear_tables(("elite_history",), guild_id)

    async def reset_reaction_role_messages(self, guild_id: int | None = None) -> None:
        await self._clear_tables(("reaction_role_messages",), guild_id)
