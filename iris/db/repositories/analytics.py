"""Repository for server analytics charts."""

import datetime

from iris.db.base import BaseRepository
from iris.utils import to_naive_utc, utc_now, utc_today


class AnalyticsRepository(BaseRepository):
    @staticmethod
    def _cutoff(days: int | None) -> datetime.datetime | None:
        if days is None:
            return None
        if days <= 0:
            raise ValueError(f"Analytics days must be positive, got {days!r}")
        return to_naive_utc(utc_now() - datetime.timedelta(days=days))

    @staticmethod
    def _date_cutoff(days: int | None) -> datetime.date | None:
        if days is None:
            return None
        if days <= 0:
            raise ValueError(f"Analytics days must be positive, got {days!r}")
        return utc_today() - datetime.timedelta(days=days)

    async def get_peak_activity_raw(self, guild_id: int, days: int | None = None) -> list[list]:
        cutoff = self._cutoff(days)
        async with self.pool.acquire() as conn:
            if cutoff is not None:
                rows = await conn.fetch("""
                    SELECT EXTRACT(DOW FROM timestamp) as day, EXTRACT(HOUR FROM timestamp) as hour, COUNT(*) as count
                    FROM messages
                    WHERE guild_id = $1 AND timestamp >= $2
                    GROUP BY day, hour
                """, guild_id, cutoff)
            else:
                rows = await conn.fetch("""
                    SELECT EXTRACT(DOW FROM timestamp) as day, EXTRACT(HOUR FROM timestamp) as hour, COUNT(*) as count
                    FROM messages
                    WHERE guild_id = $1
                    GROUP BY day, hour
                """, guild_id)
            return [[r["day"], r["hour"], r["count"]] for r in rows]

    async def get_voice_usage_raw(self, guild_id: int, days: int | None = None) -> list[list]:
        cutoff = self._cutoff(days)
        async with self.pool.acquire() as conn:
            if cutoff is not None:
                rows = await conn.fetch("""
                    SELECT channel_id, SUM(duration_minutes) as minutes
                    FROM voice_sessions
                    WHERE guild_id = $1 AND start_time >= $2
                    GROUP BY channel_id ORDER BY minutes DESC LIMIT 10
                """, guild_id, cutoff)
            else:
                rows = await conn.fetch("""
                    SELECT channel_id, SUM(duration_minutes) as minutes
                    FROM voice_sessions
                    WHERE guild_id = $1
                    GROUP BY channel_id ORDER BY minutes DESC LIMIT 10
                """, guild_id)
            return [[r["channel_id"], r["minutes"]] for r in rows]

    async def get_top_average_voice_duration(self, guild_id: int, days: int | None = None) -> list[list]:
        cutoff = self._cutoff(days)
        async with self.pool.acquire() as conn:
            if cutoff is not None:
                rows = await conn.fetch("""
                    SELECT user_id, AVG(duration_minutes) as avg_mins
                    FROM voice_sessions
                    WHERE guild_id = $1 AND start_time >= $2
                    GROUP BY user_id ORDER BY avg_mins DESC LIMIT 10
                """, guild_id, cutoff)
            else:
                rows = await conn.fetch("""
                    SELECT user_id, AVG(duration_minutes) as avg_mins
                    FROM voice_sessions
                    WHERE guild_id = $1
                    GROUP BY user_id ORDER BY avg_mins DESC LIMIT 10
                """, guild_id)
            return [[r["user_id"], r["avg_mins"]] for r in rows]

    async def get_channel_activity_raw(self, guild_id: int, days: int | None = None) -> list[list]:
        cutoff = self._date_cutoff(days)
        async with self.pool.acquire() as conn:
            if cutoff is not None:
                rows = await conn.fetch("""
                    SELECT channel_id, SUM(messages) as total
                    FROM daily_stats
                    WHERE guild_id = $1 AND channel_id <> 0 AND date >= $2
                    GROUP BY channel_id
                    HAVING SUM(messages) > 0
                    ORDER BY total DESC LIMIT 10
                """, guild_id, cutoff)
            else:
                rows = await conn.fetch("""
                    SELECT channel_id, SUM(messages) as total
                    FROM daily_stats
                    WHERE guild_id = $1 AND channel_id <> 0
                    GROUP BY channel_id
                    HAVING SUM(messages) > 0
                    ORDER BY total DESC LIMIT 10
                """, guild_id)
            return [[r["channel_id"], r["total"]] for r in rows]
