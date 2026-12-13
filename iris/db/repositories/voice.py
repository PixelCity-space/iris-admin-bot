"""Repository for active and completed voice sessions."""

import datetime

from iris.db.base import BaseRepository
from iris.utils import to_naive_utc, utc_now, utc_today


class VoiceRepository(BaseRepository):
    async def start_voice_session(
        self,
        user_id: int,
        guild_id: int,
        channel_id: int,
        joined_at: datetime.datetime,
        multiplier: float,
        is_streaming: bool,
        stream_name: str | None,
    ) -> None:
        joined_at = to_naive_utc(joined_at)
        async with self.pool.acquire() as conn:
            await conn.execute("""
                INSERT INTO active_voice_sessions (user_id, guild_id, channel_id, joined_at, multiplier, is_streaming, stream_name)
                VALUES ($1, $2, $3, $4, $5, $6, $7)
                ON CONFLICT(user_id, guild_id) DO UPDATE SET
                    channel_id = EXCLUDED.channel_id,
                    joined_at = EXCLUDED.joined_at,
                    multiplier = EXCLUDED.multiplier,
                    is_streaming = EXCLUDED.is_streaming,
                    stream_name = EXCLUDED.stream_name
            """, user_id, guild_id, channel_id, joined_at, multiplier, 1 if is_streaming else 0, stream_name)

    async def end_voice_session(self, user_id: int, guild_id: int) -> dict | None:
        async with self.pool.acquire() as conn:
            row = await conn.fetchrow(
                "DELETE FROM active_voice_sessions WHERE user_id = $1 AND guild_id = $2 RETURNING *",
                user_id,
                guild_id,
            )
            return dict(row) if row else None

    async def get_active_voice_sessions(self) -> dict[tuple[int, int], dict]:
        async with self.pool.acquire() as conn:
            rows = await conn.fetch("SELECT * FROM active_voice_sessions")
            return {(r["guild_id"], r["user_id"]): dict(r) for r in rows}

    async def log_voice_session(
        self,
        user_id: int,
        guild_id: int,
        channel_id: int,
        start_time: datetime.datetime,
        end_time: datetime.datetime,
        duration: float,
        stream_detail: str | None = None,
        is_streaming: bool = False,
    ) -> None:
        start_time = to_naive_utc(start_time)
        end_time = to_naive_utc(end_time)
        async with self.pool.acquire() as conn:
            await conn.execute("""
                INSERT INTO voice_sessions (
                    user_id, guild_id, channel_id, start_time, end_time, duration_minutes, stream_detail, is_streaming
                )
                VALUES ($1, $2, $3, $4, $5, $6, $7, $8)
            """, user_id, guild_id, channel_id, start_time, end_time, duration, stream_detail, bool(is_streaming))

    async def get_stream_history(self, guild_id: int, days: int = 7):
        cutoff = to_naive_utc(utc_now() - datetime.timedelta(days=days))
        async with self.pool.acquire() as conn:
            return await conn.fetch("""
                SELECT user_id, start_time, duration_minutes, stream_detail, channel_id
                FROM voice_sessions
                WHERE guild_id = $1
                  AND start_time >= $2
                  AND is_streaming = TRUE
                ORDER BY start_time DESC
            """, guild_id, cutoff)

    async def record_voice_overlaps(
        self,
        user_id: int,
        guild_id: int,
        partner_overlaps: list[tuple[int, float]],
    ) -> None:
        """Record bidirectional voice overlap minutes between user_id and peers for today."""
        if not partner_overlaps:
            return
        today = utc_today()
        records: list[tuple[int, int, int, datetime.date, float]] = []
        for partner_id, mins in partner_overlaps:
            if partner_id == user_id or mins <= 0:
                continue
            records.append((user_id, partner_id, guild_id, today, mins))
            records.append((partner_id, user_id, guild_id, today, mins))
        if not records:
            return
        # Deterministic lock ordering prevents PostgreSQL deadlocks under concurrent voice updates.
        records.sort(key=lambda r: (r[0], r[1], r[2], r[3]))
        async with self.pool.acquire() as conn:
            await conn.executemany("""
                INSERT INTO voice_overlaps (user_id1, user_id2, guild_id, date, overlap_minutes)
                VALUES ($1, $2, $3, $4, $5)
                ON CONFLICT(user_id1, user_id2, guild_id, date) DO UPDATE SET
                    overlap_minutes = voice_overlaps.overlap_minutes + EXCLUDED.overlap_minutes
            """, records)

    async def get_top_voice_partners(self, user_id: int, guild_id: int, days: int = 30):
        cutoff_date = utc_today() - datetime.timedelta(days=days)
        async with self.pool.acquire() as conn:
            return await conn.fetch("""
                SELECT user_id2 as partner_id, SUM(overlap_minutes) as overlap
                FROM voice_overlaps
                WHERE user_id1 = $1 AND guild_id = $2 AND date >= $3
                GROUP BY user_id2 ORDER BY overlap DESC LIMIT 10
            """, user_id, guild_id, cutoff_date)

    async def get_user_average_voice_duration(self, user_id: int, guild_id: int) -> float:
        async with self.pool.acquire() as conn:
            val = await conn.fetchval("""
                SELECT AVG(duration_minutes) FROM voice_sessions
                WHERE user_id = $1 AND guild_id = $2
            """, user_id, guild_id)
            return val or 0

