"""Repository for user activity, daily stats, leaderboards, and reaction interactions."""

import datetime
from typing import Any

from iris.config import Config
from iris.db.base import BaseRepository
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
        self._notify_activity_mutated(guild_id)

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
        self._notify_activity_mutated(guild_id)

    async def add_spotify_minutes(self, user_id: int, guild_id: int, minutes: float) -> None:
        today = utc_today()
        now = to_naive_utc(utc_now())
        async with self.pool.acquire() as conn:
            await conn.execute("""
                WITH ua AS (
                    INSERT INTO user_activity (user_id, guild_id, last_active, spotify_minutes)
                    VALUES ($1, $2, $3, $4)
                    ON CONFLICT(user_id, guild_id) DO UPDATE SET
                        spotify_minutes = user_activity.spotify_minutes + EXCLUDED.spotify_minutes
                ),
                ds AS (
                    INSERT INTO daily_stats (user_id, guild_id, channel_id, date, spotify_minutes)
                    VALUES ($1, $2, 0, $5, $4)
                    ON CONFLICT(user_id, guild_id, channel_id, date) DO UPDATE SET
                        spotify_minutes = daily_stats.spotify_minutes + EXCLUDED.spotify_minutes
                )
                SELECT 1
            """, user_id, guild_id, now, minutes, today)
        self._notify_activity_mutated(guild_id)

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
        self._notify_activity_mutated(guild_id)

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
            self._notify_activity_mutated(gid)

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

    async def get_user_profile_bundle(
        self,
        user_id: int,
        guild_id: int,
        social_days: int = 30,
        chart_days: int = 7,
        excluded_user_ids: list[int] | None = None,
        include_rank: bool = True,
    ) -> dict[str, Any] | None:
        """Fetch all data needed for /me on a single pooled connection without duplicate daily_stats scans."""
        excluded = list(excluded_user_ids or [])
        today = utc_today()
        window_days = max(social_days, chart_days)
        window_cutoff = today - datetime.timedelta(days=window_days)
        social_cutoff_date = today - datetime.timedelta(days=social_days)
        chart_cutoff_date = today - datetime.timedelta(days=chart_days)
        social_cutoff_dt = to_naive_utc(utc_now() - datetime.timedelta(days=social_days))

        async with self.pool.acquire() as conn:
            u_row = await conn.fetchrow(
                "SELECT * FROM user_activity WHERE user_id = $1 AND guild_id = $2",
                user_id,
                guild_id,
            )
            if not u_row:
                return None

            compute_rank = include_rank and user_id not in excluded
            points_total = float(u_row["points_total"] or 0.0)
            summary_row = await conn.fetchrow("""
                WITH recent_rx AS (
                    SELECT emoji, target_user_id FROM reaction_history
                    WHERE user_id = $1 AND guild_id = $2 AND timestamp >= $3
                )
                SELECT
                    (
                        SELECT AVG(duration_minutes) FROM voice_sessions
                        WHERE user_id = $1 AND guild_id = $2
                    ) AS avg_voice,
                    (
                        SELECT emoji FROM recent_rx
                        GROUP BY emoji ORDER BY COUNT(*) DESC LIMIT 1
                    ) AS top_emoji,
                    (
                        SELECT target_user_id FROM recent_rx
                        GROUP BY target_user_id ORDER BY COUNT(*) DESC LIMIT 1
                    ) AS top_target,
                    CASE WHEN $4 THEN 1 + (
                        SELECT COUNT(*) FROM user_activity
                        WHERE guild_id = $2
                          AND NOT (user_id = ANY($5::bigint[]))
                          AND points_total > $6
                    ) ELSE NULL END AS rank
            """, user_id, guild_id, social_cutoff_dt, compute_rank, excluded, points_total)

            partners = await conn.fetch("""
                SELECT user_id2 as partner_id, SUM(overlap_minutes) as overlap
                FROM voice_overlaps
                WHERE user_id1 = $1 AND guild_id = $2 AND date >= $3
                GROUP BY user_id2 ORDER BY overlap DESC LIMIT 10
            """, user_id, guild_id, social_cutoff_date)

            top_games = await conn.fetch("""
                SELECT role_name as name, total_minutes as minutes
                FROM game_activity
                WHERE user_id = $1 AND guild_id = $2 AND total_minutes > 0
                ORDER BY total_minutes DESC LIMIT 3
            """, user_id, guild_id)

            ds_rows = await conn.fetch("""
                SELECT date, channel_id, SUM(messages) as messages, SUM(points) as points, SUM(voice_minutes) as voice
                FROM daily_stats
                WHERE user_id = $1 AND guild_id = $2 AND date >= $3
                GROUP BY date, channel_id ORDER BY date ASC
            """, user_id, guild_id, window_cutoff)

        rank = summary_row["rank"] if summary_row else None
        avg_voice = (summary_row["avg_voice"] or 0) if summary_row else 0

        monthly_messages = 0
        channel_points: dict[int, float] = {}
        daily_totals: dict[datetime.date, list[float]] = {}

        for r in ds_rows:
            d = r["date"]
            pts = float(r["points"] or 0.0)
            if d >= social_cutoff_date:
                monthly_messages += int(r["messages"] or 0)
                cid = r["channel_id"]
                if cid and cid != 0:
                    channel_points[cid] = channel_points.get(cid, 0.0) + pts
            if d >= chart_cutoff_date:
                bucket = daily_totals.get(d)
                v_mins = float(r["voice"] or 0.0)
                if bucket is None:
                    daily_totals[d] = [pts, v_mins]
                else:
                    bucket[0] += pts
                    bucket[1] += v_mins

        top_channel = max(channel_points, key=lambda cid: channel_points[cid]) if channel_points else None
        daily_activity = [(d, vals[0], vals[1]) for d, vals in daily_totals.items()]

        return {
            "u_raw": dict(u_row),
            "rank": rank,
            "social": {
                "top_emoji": summary_row["top_emoji"] if summary_row else None,
                "top_target": summary_row["top_target"] if summary_row else None,
                "top_channel": top_channel,
            },
            "partners": partners,
            "top_games": top_games,
            "avg_voice": avg_voice,
            "monthly_messages": monthly_messages,
            "daily_activity": daily_activity,
        }

    async def get_user_rank(
        self,
        user_id: int,
        guild_id: int,
        days: int | None = None,
        excluded_user_ids: list[int] | None = None,
    ):
        if days is not None and days <= 0:
            raise ValueError(f"days must be positive, got {days!r}")
        excluded = list(excluded_user_ids or [])
        async with self.pool.acquire() as conn:
            if days is not None:
                cutoff = utc_today() - datetime.timedelta(days=days)
                return await conn.fetchval("""
                    WITH period_points AS (
                        SELECT user_id, SUM(points) as total_points
                        FROM daily_stats
                        WHERE guild_id = $1 AND date >= $2 AND NOT (user_id = ANY($4::bigint[]))
                        GROUP BY user_id
                    ),
                    target AS (
                        SELECT total_points FROM period_points WHERE user_id = $3
                    )
                    SELECT CASE WHEN EXISTS (SELECT 1 FROM target)
                        THEN 1 + (
                            SELECT COUNT(*) FROM period_points
                            WHERE total_points > (SELECT total_points FROM target)
                        )
                        ELSE NULL END
                """, guild_id, cutoff, user_id, excluded)
            return await conn.fetchval("""
                WITH target AS (
                    SELECT points_total FROM user_activity
                    WHERE user_id = $2 AND guild_id = $1 AND NOT (user_id = ANY($3::bigint[]))
                )
                SELECT CASE WHEN EXISTS (SELECT 1 FROM target)
                    THEN 1 + (
                        SELECT COUNT(*) FROM user_activity
                        WHERE guild_id = $1
                          AND NOT (user_id = ANY($3::bigint[]))
                          AND points_total > (SELECT points_total FROM target)
                    )
                    ELSE NULL END
            """, guild_id, user_id, excluded)

    async def get_leaderboard_data(
        self,
        guild_id: int,
        days: int | None = None,
        limit: int = 20,
        excluded_user_ids: list[int] | None = None,
    ) -> dict[int, dict]:
        if days is not None and days <= 0:
            raise ValueError(f"days must be positive, got {days!r}")
        if limit <= 0:
            raise ValueError(f"limit must be positive, got {limit!r}")
        excluded = list(excluded_user_ids or [])
        async with self.pool.acquire() as conn:
            if days is not None:
                cutoff = utc_today() - datetime.timedelta(days=days)
                rows = await conn.fetch("""
                    SELECT user_id, SUM(messages) as messages, SUM(reactions) as reactions,
                           SUM(voice_minutes) as voice, SUM(points) as points,
                           SUM(stream_minutes) as stream, SUM(media_count) as media
                    FROM daily_stats
                    WHERE guild_id = $1 AND date >= $2 AND NOT (user_id = ANY($4::bigint[]))
                    GROUP BY user_id ORDER BY points DESC LIMIT $3
                """, guild_id, cutoff, limit, excluded)
            else:
                rows = await conn.fetch("""
                    SELECT user_id, message_count as messages, reaction_count as reactions,
                           voice_minutes as voice, points_total as points,
                           stream_minutes as stream, media_count as media
                    FROM user_activity
                    WHERE guild_id = $1 AND NOT (user_id = ANY($3::bigint[]))
                    ORDER BY points_total DESC LIMIT $2
                """, guild_id, limit, excluded)
            return {r["user_id"]: dict(r) for r in rows}

    async def get_user_stats_for_period(self, user_id: int, guild_id: int, days: int) -> dict:
        if days <= 0:
            raise ValueError(f"days must be positive, got {days!r}")
        cutoff = utc_today() - datetime.timedelta(days=days)
        async with self.pool.acquire() as conn:
            row = await conn.fetchrow("""
                SELECT SUM(messages) as messages, SUM(reactions) as reactions,
                       SUM(voice_minutes) as voice, SUM(points) as points,
                       SUM(stream_minutes) as stream, SUM(media_count) as media,
                       SUM(spotify_minutes) as spotify
                FROM daily_stats
                WHERE user_id = $1 AND guild_id = $2 AND date >= $3
            """, user_id, guild_id, cutoff)
            if row and any(v is not None for v in dict(row).values()):
                return {k: (v or 0) for k, v in dict(row).items()}
            return {"messages": 0, "reactions": 0, "voice": 0, "points": 0, "stream": 0, "media": 0, "spotify": 0}

    async def get_inactive_users(
        self,
        guild_id: int,
        days: int,
        user_ids: list[int] | None = None,
    ) -> dict[int, dict]:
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

