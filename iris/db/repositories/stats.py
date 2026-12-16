"""Read-only repository for leaderboards, user ranks, period stats, and /me profile bundles."""

import datetime
from typing import Any

from iris.db.base import BaseRepository, require_positive_int
from iris.utils import to_naive_utc, utc_now, utc_today


def _aggregate_daily_stats(
    ds_rows: list[Any],
    social_cutoff_date: datetime.date,
    chart_cutoff_date: datetime.date,
) -> tuple[int, int | None, list[tuple[datetime.date, float, float]]]:
    """Summarize daily_stats rows into monthly message totals, favorite channel, and chart series."""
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
    return monthly_messages, top_channel, daily_activity


class StatsRepository(BaseRepository):
    """Queries aggregated user stats, rankings, leaderboards, and /me profile bundles."""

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
        social_days = require_positive_int(social_days, "social_days")
        chart_days = require_positive_int(chart_days, "chart_days")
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

            points_total = float(u_row["points_total"] or 0.0)
            compute_rank = include_rank and user_id not in excluded and points_total > 0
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
        monthly_messages, top_channel, daily_activity = _aggregate_daily_stats(
            ds_rows, social_cutoff_date, chart_cutoff_date
        )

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
                    SELECT CASE WHEN EXISTS (SELECT 1 FROM target WHERE total_points > 0)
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
                SELECT CASE WHEN EXISTS (SELECT 1 FROM target WHERE points_total > 0)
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

    async def get_leaderboard_users_data(
        self,
        guild_id: int,
        user_ids: list[int],
        days: int | None = None,
    ) -> dict[int, dict]:
        """Fetch leaderboard stat buckets for specific user_ids not present in the top-N slice."""
        if not user_ids:
            return {}
        if days is not None and days <= 0:
            raise ValueError(f"days must be positive, got {days!r}")
        async with self.pool.acquire() as conn:
            if days is not None:
                cutoff = utc_today() - datetime.timedelta(days=days)
                rows = await conn.fetch("""
                    SELECT user_id, SUM(messages) as messages, SUM(reactions) as reactions,
                           SUM(voice_minutes) as voice, SUM(points) as points,
                           SUM(stream_minutes) as stream, SUM(media_count) as media
                    FROM daily_stats
                    WHERE guild_id = $1 AND date >= $2 AND user_id = ANY($3::bigint[])
                    GROUP BY user_id
                """, guild_id, cutoff, list(user_ids))
            else:
                rows = await conn.fetch("""
                    SELECT user_id, message_count as messages, reaction_count as reactions,
                           voice_minutes as voice, points_total as points,
                           stream_minutes as stream, media_count as media
                    FROM user_activity
                    WHERE guild_id = $1 AND user_id = ANY($2::bigint[])
                """, guild_id, list(user_ids))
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

