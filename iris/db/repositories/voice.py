"""Repository for active and completed voice sessions."""

import datetime

from iris.db.base import BaseRepository
from iris.utils import ensure_utc, to_naive_utc, utc_now, utc_today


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
        is_qualified: bool = False,
    ) -> None:
        joined_at = to_naive_utc(joined_at)
        async with self.pool.acquire() as conn:
            await conn.execute("""
                INSERT INTO active_voice_sessions (
                    user_id, guild_id, channel_id, joined_at, multiplier, is_streaming, stream_name, is_qualified
                )
                VALUES ($1, $2, $3, $4, $5, $6, $7, $8)
                ON CONFLICT(user_id, guild_id) DO UPDATE SET
                    channel_id = EXCLUDED.channel_id,
                    joined_at = EXCLUDED.joined_at,
                    multiplier = EXCLUDED.multiplier,
                    is_streaming = EXCLUDED.is_streaming,
                    stream_name = EXCLUDED.stream_name,
                    is_qualified = EXCLUDED.is_qualified
            """, user_id, guild_id, channel_id, joined_at, multiplier, 1 if is_streaming else 0, stream_name, 1 if is_qualified else 0)

    async def get_active_voice_sessions(self) -> dict[tuple[int, int], dict]:
        async with self.pool.acquire() as conn:
            rows = await conn.fetch("SELECT * FROM active_voice_sessions")
            return {(r["guild_id"], r["user_id"]): dict(r) for r in rows}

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

    async def start_voice_sessions_batch(self, records: list[tuple]) -> None:
        """Batch-upsert active voice sessions during startup reconciliation."""
        if not records:
            return
        normalized = [
            (uid, gid, cid, to_naive_utc(joined_at), mult, 1 if is_streaming else 0, sname, 1 if is_qualified else 0)
            for uid, gid, cid, joined_at, mult, is_streaming, sname, is_qualified in records
        ]
        async with self.pool.acquire() as conn:
            await conn.executemany("""
                INSERT INTO active_voice_sessions (
                    user_id, guild_id, channel_id, joined_at, multiplier, is_streaming, stream_name, is_qualified
                )
                VALUES ($1, $2, $3, $4, $5, $6, $7, $8)
                ON CONFLICT(user_id, guild_id) DO UPDATE SET
                    channel_id = EXCLUDED.channel_id,
                    joined_at = EXCLUDED.joined_at,
                    multiplier = EXCLUDED.multiplier,
                    is_streaming = EXCLUDED.is_streaming,
                    stream_name = EXCLUDED.stream_name,
                    is_qualified = EXCLUDED.is_qualified
            """, normalized)

    async def finalize_voice_session_tx(
        self,
        user_id: int,
        guild_id: int,
        channel_id: int,
        now: datetime.datetime,
        multiplier: float,
        is_streaming: bool,
        stream_name: str | None,
        is_qualified: bool,
        overlap_fn=None,
        *,
        out_stats: dict | None = None,
    ) -> float | None:
        """End active voice session and persist minutes, session log, and overlaps on one connection."""
        today = utc_today()
        now_naive = to_naive_utc(now)

        async with self.pool.acquire() as conn:
            sess_row = await conn.fetchrow(
                "DELETE FROM active_voice_sessions WHERE user_id = $1 AND guild_id = $2 RETURNING *",
                user_id,
                guild_id,
            )
            if not sess_row:
                return None

            start = ensure_utc(sess_row["joined_at"])
            if start is None:
                raise ValueError(
                    f"Corrupt active_voice_sessions row for user={user_id}, guild={guild_id}: joined_at must not be None"
                )
            mins = (now - start).total_seconds() / 60
            if mins <= 0:
                return 0.0

            if multiplier is None:
                raise ValueError(f"Voice session multiplier must not be None (user_id={user_id}, guild_id={guild_id})")
            rate = float(multiplier)
            points = mins * rate
            stream_inc = mins if is_streaming else 0.0
            qualified_inc = mins if is_qualified else 0.0

            await conn.execute("""
                WITH ua AS (
                    INSERT INTO user_activity (
                        user_id, guild_id, last_active,
                        voice_minutes, qualified_voice_minutes, points_total, stream_minutes
                    )
                    VALUES ($1, $2, $3, $4, $5, $6, $7)
                    ON CONFLICT(user_id, guild_id) DO UPDATE SET
                        last_active = EXCLUDED.last_active,
                        voice_minutes = user_activity.voice_minutes + EXCLUDED.voice_minutes,
                        qualified_voice_minutes = user_activity.qualified_voice_minutes + EXCLUDED.qualified_voice_minutes,
                        points_total = user_activity.points_total + EXCLUDED.points_total,
                        stream_minutes = user_activity.stream_minutes + EXCLUDED.stream_minutes
                ),
                ds AS (
                    INSERT INTO daily_stats (user_id, guild_id, channel_id, date, voice_minutes, points, stream_minutes)
                    VALUES ($1, $2, $8, $9, $4, $6, $7)
                    ON CONFLICT(user_id, guild_id, channel_id, date) DO UPDATE SET
                        voice_minutes = daily_stats.voice_minutes + EXCLUDED.voice_minutes,
                        points = daily_stats.points + EXCLUDED.points,
                        stream_minutes = daily_stats.stream_minutes + EXCLUDED.stream_minutes
                )
                SELECT 1
            """, user_id, guild_id, now_naive, mins, qualified_inc, points, stream_inc, channel_id, today)

            if channel_id:
                start_naive = to_naive_utc(start)
                await conn.execute("""
                    INSERT INTO voice_sessions (
                        user_id, guild_id, channel_id, start_time, end_time, duration_minutes, stream_detail, is_streaming
                    )
                    VALUES ($1, $2, $3, $4, $5, $6, $7, $8)
                """, user_id, guild_id, channel_id, start_naive, now_naive, mins, stream_name, is_streaming)

                if overlap_fn is not None:
                    partner_overlaps = overlap_fn(start)
                    if partner_overlaps:
                        overlap_records = []
                        for partner_id, o_mins in partner_overlaps:
                            if partner_id == user_id or o_mins <= 0:
                                continue
                            overlap_records.append((user_id, partner_id, guild_id, today, o_mins))
                            overlap_records.append((partner_id, user_id, guild_id, today, o_mins))
                        if overlap_records:
                            overlap_records.sort(key=lambda r: (r[0], r[1], r[2], r[3]))
                            await conn.executemany("""
                                INSERT INTO voice_overlaps (user_id1, user_id2, guild_id, date, overlap_minutes)
                                VALUES ($1, $2, $3, $4, $5)
                                ON CONFLICT(user_id1, user_id2, guild_id, date) DO UPDATE SET
                                    overlap_minutes = voice_overlaps.overlap_minutes + EXCLUDED.overlap_minutes
                            """, overlap_records)
            if out_stats is not None:
                qual_total = await conn.fetchval(
                    "SELECT qualified_voice_minutes FROM user_activity WHERE user_id = $1 AND guild_id = $2",
                    user_id,
                    guild_id,
                )
                out_stats["qualified_voice_minutes"] = float(qual_total or 0.0)

            self._notify_activity_mutated(guild_id)
            return mins

