"""Repository for user activity writes, inactivity state, and basic user lookups."""

import datetime

from iris.config import Config
from iris.db.base import BaseRepository, require_positive_int
from iris.utils import to_naive_utc, utc_now, utc_today


class ActivityRepository(BaseRepository):
    async def update_activity(self, user_id: int, guild_id: int, joined_at=None) -> None:
        now = to_naive_utc(utc_now())
        joined = to_naive_utc(joined_at)
        async with self.pool.acquire() as conn:
            await conn.execute("""
                INSERT INTO user_activity (user_id, guild_id, last_active, joined_at) VALUES ($1, $2, $3, $4)
                ON CONFLICT(user_id, guild_id) DO UPDATE SET
                    last_active = EXCLUDED.last_active,
                    joined_at = COALESCE(user_activity.joined_at, EXCLUDED.joined_at)
            """, user_id, guild_id, now, joined)

    async def ensure_users_exist(self, guild_id: int, records: list[tuple[int, datetime.datetime | None]]) -> None:
        if not records:
            return
        now = to_naive_utc(utc_now())
        user_ids = [uid for uid, _joined in records]
        guild_ids = [guild_id] * len(records)
        last_actives = [now] * len(records)
        joined_ats = [to_naive_utc(joined) for _uid, joined in records]
        async with self.pool.acquire() as conn:
            await conn.execute("""
                INSERT INTO user_activity (user_id, guild_id, last_active, joined_at)
                SELECT * FROM UNNEST($1::bigint[], $2::bigint[], $3::timestamp[], $4::timestamp[])
                ON CONFLICT(user_id, guild_id) DO UPDATE SET
                    joined_at = COALESCE(user_activity.joined_at, EXCLUDED.joined_at)
            """, user_ids, guild_ids, last_actives, joined_ats)

    async def set_returned_at(self, user_id: int, guild_id: int, timestamp: datetime.datetime | None) -> None:
        timestamp = to_naive_utc(timestamp)
        async with self.pool.acquire() as conn:
            await conn.execute("""
                UPDATE user_activity SET returned_at = $1
                WHERE user_id = $2 AND guild_id = $3
            """, timestamp, user_id, guild_id)

    async def record_message_activity(
        self,
        user_id: int,
        guild_id: int,
        channel_id: int,
        points: float = 1,
        has_media: bool = False,
        media_bonus: float = 0,
        joined_at: datetime.datetime | None = None,
    ) -> None:
        today = utc_today()
        now = to_naive_utc(utc_now())
        joined = to_naive_utc(joined_at)
        media_inc = 1 if has_media else 0
        total_points = points + (media_bonus if has_media else 0)

        async with self.pool.acquire() as conn:
            await conn.execute("""
                WITH ua AS (
                    INSERT INTO user_activity (
                        user_id, guild_id, last_active, joined_at, message_count, media_count, points_total
                    )
                    VALUES ($1, $2, $3, $4, 1, $5, $6)
                    ON CONFLICT(user_id, guild_id) DO UPDATE SET
                        last_active = EXCLUDED.last_active,
                        joined_at = COALESCE(user_activity.joined_at, EXCLUDED.joined_at),
                        message_count = user_activity.message_count + 1,
                        media_count = user_activity.media_count + EXCLUDED.media_count,
                        points_total = user_activity.points_total + EXCLUDED.points_total
                ),
                ds AS (
                    INSERT INTO daily_stats (user_id, guild_id, channel_id, date, messages, media_count, points)
                    VALUES ($1, $2, $7, $8, 1, $5, $6)
                    ON CONFLICT(user_id, guild_id, channel_id, date) DO UPDATE SET
                        messages = daily_stats.messages + 1,
                        media_count = daily_stats.media_count + EXCLUDED.media_count,
                        points = daily_stats.points + EXCLUDED.points
                )
                SELECT 1
            """, user_id, guild_id, now, joined, media_inc, total_points, channel_id, today)
        self._notify_domain_mutated("activity", guild_id)
        if has_media:
            self._notify_domain_mutated("elites", guild_id)

    async def record_reaction_activity(
        self,
        user_id: int,
        guild_id: int,
        channel_id: int,
        points: float = 1,
        joined_at: datetime.datetime | None = None,
    ) -> None:
        today = utc_today()
        now = to_naive_utc(utc_now())
        joined = to_naive_utc(joined_at)

        async with self.pool.acquire() as conn:
            await conn.execute("""
                WITH ua AS (
                    INSERT INTO user_activity (user_id, guild_id, last_active, joined_at, reaction_count, points_total)
                    VALUES ($1, $2, $3, $4, 1, $5)
                    ON CONFLICT(user_id, guild_id) DO UPDATE SET
                        last_active = EXCLUDED.last_active,
                        joined_at = COALESCE(user_activity.joined_at, EXCLUDED.joined_at),
                        reaction_count = user_activity.reaction_count + 1,
                        points_total = user_activity.points_total + EXCLUDED.points_total
                ),
                ds AS (
                    INSERT INTO daily_stats (user_id, guild_id, channel_id, date, reactions, points)
                    VALUES ($1, $2, $6, $7, 1, $5)
                    ON CONFLICT(user_id, guild_id, channel_id, date) DO UPDATE SET
                        reactions = daily_stats.reactions + 1,
                        points = daily_stats.points + EXCLUDED.points
                )
                SELECT 1
            """, user_id, guild_id, now, joined, points, channel_id, today)
        self._notify_domain_mutated("activity", guild_id)

    async def add_spotify_minutes(self, user_id: int, guild_id: int, minutes: float) -> None:
        await self.add_spotify_minutes_batch([(user_id, guild_id, minutes)])

    async def add_spotify_minutes_batch(self, records: list[tuple[int, int, float]]) -> None:
        """Batch-persist (user_id, guild_id, minutes) Spotify increments on one pooled connection."""
        if not records:
            return
        today = utc_today()
        now = to_naive_utc(utc_now())
        by_user: dict[tuple[int, int], float] = {}
        for uid, gid, mins in records:
            key = (uid, gid)
            by_user[key] = by_user.get(key, 0.0) + mins

        u_ids = [k[0] for k in by_user]
        g_ids = [k[1] for k in by_user]
        nows = [now] * len(by_user)
        mins_list = list(by_user.values())
        c_ids = [0] * len(by_user)
        dates = [today] * len(by_user)

        async with self.pool.acquire() as conn:
            await conn.execute("""
                INSERT INTO user_activity (user_id, guild_id, last_active, spotify_minutes)
                SELECT * FROM UNNEST($1::bigint[], $2::bigint[], $3::timestamp[], $4::real[])
                ON CONFLICT(user_id, guild_id) DO UPDATE SET
                    spotify_minutes = user_activity.spotify_minutes + EXCLUDED.spotify_minutes
            """, u_ids, g_ids, nows, mins_list)
            await conn.execute("""
                INSERT INTO daily_stats (user_id, guild_id, channel_id, date, spotify_minutes)
                SELECT * FROM UNNEST($1::bigint[], $2::bigint[], $3::bigint[], $4::date[], $5::real[])
                ON CONFLICT(user_id, guild_id, channel_id, date) DO UPDATE SET
                    spotify_minutes = daily_stats.spotify_minutes + EXCLUDED.spotify_minutes
            """, u_ids, g_ids, c_ids, dates, mins_list)
        for gid in {k[1] for k in by_user}:
            self._notify_domain_mutated("activity", gid)
            self._notify_domain_mutated("elites", gid)

    async def add_voice_minutes(
        self,
        user_id: int,
        guild_id: int,
        channel_id: int,
        minutes: float,
        multiplier: float | None = None,
        is_streaming: bool = False,
        is_qualified: bool = False,
    ) -> None:
        today = utc_today()
        now = to_naive_utc(utc_now())
        rate = multiplier if multiplier is not None else Config.POINTS_VOICE
        points = minutes * rate
        stream_inc = minutes if is_streaming else 0.0
        qualified_inc = minutes if is_qualified else 0.0

        async with self.pool.acquire() as conn:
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
            """, user_id, guild_id, now, minutes, qualified_inc, points, stream_inc, channel_id, today)
        self._notify_domain_mutated("activity", guild_id)
        self._notify_domain_mutated("voice", guild_id)
        if is_streaming:
            self._notify_domain_mutated("elites", guild_id)

    async def flush_activity_batch(
        self,
        user_records: list[tuple[int, int, datetime.datetime, datetime.datetime | None, int, int, int, float]],
        daily_records: list[tuple[int, int, int, datetime.date, int, int, int, float]],
        reaction_logs: list[tuple[int, int, int, int, int, str, datetime.datetime]] | None = None,
    ) -> None:
        """Persist coalesced message, reaction, and interaction increments on one connection."""
        rx_logs = reaction_logs or []
        if not user_records and not daily_records and not rx_logs:
            return
        async with self.pool.acquire() as conn:
            if user_records:
                u_ids = [r[0] for r in user_records]
                g_ids = [r[1] for r in user_records]
                last_actives = [to_naive_utc(r[2]) for r in user_records]
                joined_ats = [to_naive_utc(r[3]) for r in user_records]
                msg_incs = [r[4] for r in user_records]
                rx_incs = [r[5] for r in user_records]
                media_incs = [r[6] for r in user_records]
                pts_incs = [r[7] for r in user_records]
                await conn.execute("""
                    INSERT INTO user_activity (
                        user_id, guild_id, last_active, joined_at,
                        message_count, reaction_count, media_count, points_total
                    )
                    SELECT * FROM UNNEST(
                        $1::bigint[], $2::bigint[], $3::timestamp[], $4::timestamp[],
                        $5::integer[], $6::integer[], $7::integer[], $8::real[]
                    )
                    ON CONFLICT(user_id, guild_id) DO UPDATE SET
                        last_active = GREATEST(COALESCE(user_activity.last_active, EXCLUDED.last_active), EXCLUDED.last_active),
                        joined_at = COALESCE(user_activity.joined_at, EXCLUDED.joined_at),
                        message_count = user_activity.message_count + EXCLUDED.message_count,
                        reaction_count = user_activity.reaction_count + EXCLUDED.reaction_count,
                        media_count = user_activity.media_count + EXCLUDED.media_count,
                        points_total = user_activity.points_total + EXCLUDED.points_total
                """, u_ids, g_ids, last_actives, joined_ats, msg_incs, rx_incs, media_incs, pts_incs)

            if daily_records:
                d_uids = [r[0] for r in daily_records]
                d_gids = [r[1] for r in daily_records]
                d_cids = [r[2] for r in daily_records]
                d_dates = [r[3] for r in daily_records]
                d_msgs = [r[4] for r in daily_records]
                d_rxs = [r[5] for r in daily_records]
                d_media = [r[6] for r in daily_records]
                d_pts = [r[7] for r in daily_records]
                await conn.execute("""
                    INSERT INTO daily_stats (
                        user_id, guild_id, channel_id, date,
                        messages, reactions, media_count, points
                    )
                    SELECT * FROM UNNEST(
                        $1::bigint[], $2::bigint[], $3::bigint[], $4::date[],
                        $5::integer[], $6::integer[], $7::integer[], $8::real[]
                    )
                    ON CONFLICT(user_id, guild_id, channel_id, date) DO UPDATE SET
                        messages = daily_stats.messages + EXCLUDED.messages,
                        reactions = daily_stats.reactions + EXCLUDED.reactions,
                        media_count = daily_stats.media_count + EXCLUDED.media_count,
                        points = daily_stats.points + EXCLUDED.points
                """, d_uids, d_gids, d_cids, d_dates, d_msgs, d_rxs, d_media, d_pts)

            if rx_logs:
                r_uids = [r[0] for r in rx_logs]
                r_targets = [r[1] for r in rx_logs]
                r_gids = [r[2] for r in rx_logs]
                r_cids = [r[3] for r in rx_logs]
                r_mids = [r[4] for r in rx_logs]
                r_emojis = [r[5] for r in rx_logs]
                r_ts = [to_naive_utc(r[6]) for r in rx_logs]
                await conn.execute("""
                    INSERT INTO reaction_history (
                        user_id, target_user_id, guild_id, channel_id, message_id, emoji, timestamp
                    )
                    SELECT * FROM UNNEST(
                        $1::bigint[], $2::bigint[], $3::bigint[], $4::bigint[],
                        $5::bigint[], $6::text[], $7::timestamp[]
                    )
                """, r_uids, r_targets, r_gids, r_cids, r_mids, r_emojis, r_ts)

        for gid in {r[1] for r in user_records} | {r[1] for r in daily_records}:
            self._notify_domain_mutated("activity", gid)
        for gid in {r[1] for r in user_records if r[6] > 0} | {r[1] for r in daily_records if r[6] > 0}:
            self._notify_domain_mutated("elites", gid)

    async def get_returned_at(self, user_id: int, guild_id: int) -> datetime.datetime | None:
        """Fetch only returned_at for Stage 2 grace-period checks."""
        async with self.pool.acquire() as conn:
            return await conn.fetchval(
                "SELECT returned_at FROM user_activity WHERE user_id = $1 AND guild_id = $2",
                user_id,
                guild_id,
            )

    async def get_user_data(self, user_id: int, guild_id: int) -> dict | None:
        async with self.pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT * FROM user_activity WHERE user_id = $1 AND guild_id = $2",
                user_id,
                guild_id,
            )
            return dict(row) if row else None

    async def get_guild_export_users(self, guild_id: int) -> dict[int, dict]:
        """Fetch only the user_activity columns required by ServerExporter."""
        async with self.pool.acquire() as conn:
            rows = await conn.fetch("""
                SELECT user_id, last_active, returned_at, message_count, reaction_count, voice_minutes
                FROM user_activity WHERE guild_id = $1
            """, guild_id)
            return {r["user_id"]: dict(r) for r in rows}

    async def clear_returned_at_batch(self, guild_id: int, user_ids: list[int]) -> None:
        """Clear returned_at for multiple guild users in a single query."""
        if not user_ids:
            return
        async with self.pool.acquire() as conn:
            await conn.execute(
                "UPDATE user_activity SET returned_at = NULL WHERE guild_id = $1 AND user_id = ANY($2::bigint[])",
                guild_id,
                list(user_ids),
            )

    async def get_inactive_users(
        self,
        guild_id: int,
        days: int,
        user_ids: list[int] | None = None,
    ) -> dict[int, dict]:
        days = require_positive_int(days, "days")
        if user_ids is not None and not user_ids:
            return {}
        cutoff = to_naive_utc(utc_now() - datetime.timedelta(days=days))
        async with self.pool.acquire() as conn:
            if user_ids is not None:
                rows = await conn.fetch("""
                    SELECT user_id, last_active, returned_at FROM user_activity
                    WHERE guild_id = $1
                      AND user_id = ANY($3::bigint[])
                      AND (last_active < $2 OR returned_at IS NOT NULL)
                """, guild_id, cutoff, list(user_ids))
            else:
                rows = await conn.fetch("""
                    SELECT user_id, last_active, returned_at FROM user_activity
                    WHERE guild_id = $1 AND (last_active < $2 OR returned_at IS NOT NULL)
                """, guild_id, cutoff)
            return {r["user_id"]: dict(r) for r in rows}

    async def log_reaction_interaction(
        self, user_id: int, target_user_id: int, guild_id: int, channel_id: int, message_id: int, emoji: str
    ) -> None:
        now = to_naive_utc(utc_now())
        async with self.pool.acquire() as conn:
            await conn.execute("""
                INSERT INTO reaction_history (user_id, target_user_id, guild_id, channel_id, message_id, emoji, timestamp)
                VALUES ($1, $2, $3, $4, $5, $6, $7)
            """, user_id, target_user_id, guild_id, channel_id, message_id, emoji, now)

