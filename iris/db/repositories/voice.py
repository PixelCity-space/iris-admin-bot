"""Repository for active and completed voice sessions."""

import datetime

from iris.db.base import BaseRepository, require_positive_int
from iris.utils import ensure_utc, to_naive_utc, utc_now, utc_today


def _split_utc_day_slices(start: datetime.datetime, end: datetime.datetime) -> list[tuple[datetime.date, float]]:
    """Split [start, end) into per-UTC-date minute durations so midnight boundaries attribute accurately."""
    slices: list[tuple[datetime.date, float]] = []
    cur = start
    while cur < end:
        next_midnight = datetime.datetime.combine(
            cur.date() + datetime.timedelta(days=1),
            datetime.time.min,
            tzinfo=datetime.UTC,
        )
        seg_end = min(end, next_midnight)
        seg_mins = (seg_end - cur).total_seconds() / 60
        if seg_mins > 0:
            slices.append((cur.date(), seg_mins))
        cur = seg_end
    return slices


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
        touch_activity: bool = False,
    ) -> None:
        joined_at_naive = to_naive_utc(joined_at)
        async with self.pool.acquire() as conn:
            if touch_activity:
                await conn.execute("""
                    WITH avs AS (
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
                    ),
                    ua AS (
                        INSERT INTO user_activity (user_id, guild_id, last_active)
                        VALUES ($1, $2, $4)
                        ON CONFLICT(user_id, guild_id) DO UPDATE SET
                            last_active = EXCLUDED.last_active
                    )
                    SELECT 1
                """, user_id, guild_id, channel_id, joined_at_naive, multiplier, 1 if is_streaming else 0, stream_name, 1 if is_qualified else 0)
            else:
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
                """, user_id, guild_id, channel_id, joined_at_naive, multiplier, 1 if is_streaming else 0, stream_name, 1 if is_qualified else 0)

    async def get_active_voice_sessions(self) -> dict[tuple[int, int], dict]:
        async with self.pool.acquire() as conn:
            rows = await conn.fetch("SELECT * FROM active_voice_sessions")
            return {(r["guild_id"], r["user_id"]): dict(r) for r in rows}

    async def get_stream_history(self, guild_id: int, days: int = 7, limit: int | None = None):
        days = require_positive_int(days, "days")
        if limit is not None:
            limit = require_positive_int(limit, "limit")
        cutoff = to_naive_utc(utc_now() - datetime.timedelta(days=days))
        async with self.pool.acquire() as conn:
            if limit is not None:
                return await conn.fetch("""
                    SELECT user_id, start_time, duration_minutes, stream_detail, channel_id
                    FROM voice_sessions
                    WHERE guild_id = $1
                      AND start_time >= $2
                      AND is_streaming = TRUE
                    ORDER BY start_time DESC
                    LIMIT $3
                """, guild_id, cutoff, limit)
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
        uids = [r[0] for r in records]
        gids = [r[1] for r in records]
        cids = [r[2] for r in records]
        joined_ats = [to_naive_utc(r[3]) for r in records]
        mults = [r[4] for r in records]
        stream_flags = [1 if r[5] else 0 for r in records]
        snames = [r[6] for r in records]
        qual_flags = [1 if r[7] else 0 for r in records]
        async with self.pool.acquire() as conn:
            await conn.execute("""
                INSERT INTO active_voice_sessions (
                    user_id, guild_id, channel_id, joined_at, multiplier, is_streaming, stream_name, is_qualified
                )
                SELECT * FROM UNNEST(
                    $1::bigint[], $2::bigint[], $3::bigint[], $4::timestamp[],
                    $5::real[], $6::integer[], $7::text[], $8::integer[]
                )
                ON CONFLICT(user_id, guild_id) DO UPDATE SET
                    channel_id = EXCLUDED.channel_id,
                    joined_at = EXCLUDED.joined_at,
                    multiplier = EXCLUDED.multiplier,
                    is_streaming = EXCLUDED.is_streaming,
                    stream_name = EXCLUDED.stream_name,
                    is_qualified = EXCLUDED.is_qualified
            """, uids, gids, cids, joined_ats, mults, stream_flags, snames, qual_flags)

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
        channel_id = require_positive_int(channel_id, "channel_id")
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

            day_slices = _split_utc_day_slices(start, now) or [(utc_today(), 0.0)]
            ds_uids = [user_id] * len(day_slices)
            ds_gids = [guild_id] * len(day_slices)
            ds_cids = [channel_id] * len(day_slices)
            ds_dates = [d for d, _ in day_slices]
            ds_mins = [m for _, m in day_slices]
            ds_pts = [m * rate for _, m in day_slices]
            ds_streams = [m if is_streaming else 0.0 for _, m in day_slices]

            await conn.execute("""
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
            """, user_id, guild_id, now_naive, mins, qualified_inc, points, stream_inc)

            await conn.execute("""
                INSERT INTO daily_stats (user_id, guild_id, channel_id, date, voice_minutes, points, stream_minutes)
                SELECT * FROM UNNEST($1::bigint[], $2::bigint[], $3::bigint[], $4::date[], $5::real[], $6::real[], $7::real[])
                ON CONFLICT(user_id, guild_id, channel_id, date) DO UPDATE SET
                    voice_minutes = daily_stats.voice_minutes + EXCLUDED.voice_minutes,
                    points = daily_stats.points + EXCLUDED.points,
                    stream_minutes = daily_stats.stream_minutes + EXCLUDED.stream_minutes
            """, ds_uids, ds_gids, ds_cids, ds_dates, ds_mins, ds_pts, ds_streams)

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
                        o_start = now - datetime.timedelta(minutes=o_mins)
                        for o_date, seg_o_mins in _split_utc_day_slices(o_start, now):
                            overlap_records.append((user_id, partner_id, guild_id, o_date, seg_o_mins))
                            overlap_records.append((partner_id, user_id, guild_id, o_date, seg_o_mins))
                    if overlap_records:
                        overlap_records.sort(key=lambda r: (r[0], r[1], r[2], r[3]))
                        o_u1 = [r[0] for r in overlap_records]
                        o_u2 = [r[1] for r in overlap_records]
                        o_gids = [r[2] for r in overlap_records]
                        o_dates = [r[3] for r in overlap_records]
                        o_mins_list = [r[4] for r in overlap_records]
                        await conn.execute("""
                            INSERT INTO voice_overlaps (user_id1, user_id2, guild_id, date, overlap_minutes)
                            SELECT * FROM UNNEST($1::bigint[], $2::bigint[], $3::bigint[], $4::date[], $5::real[])
                            ON CONFLICT(user_id1, user_id2, guild_id, date) DO UPDATE SET
                                overlap_minutes = voice_overlaps.overlap_minutes + EXCLUDED.overlap_minutes
                        """, o_u1, o_u2, o_gids, o_dates, o_mins_list)
            if out_stats is not None:
                qual_total = await conn.fetchval(
                    "SELECT qualified_voice_minutes FROM user_activity WHERE user_id = $1 AND guild_id = $2",
                    user_id,
                    guild_id,
                )
                out_stats["qualified_voice_minutes"] = float(qual_total or 0.0)

            self._notify_domain_mutated("activity", guild_id)
            self._notify_domain_mutated("voice", guild_id)
            if is_streaming:
                self._notify_domain_mutated("elites", guild_id)
            return mins

