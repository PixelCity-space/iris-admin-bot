"""Repository for game tracking, sessions, and player roles."""

import datetime

from iris.db.base import BaseRepository, require_positive_int
from iris.utils import to_naive_utc, utc_now, utc_today


class GamesRepository(BaseRepository):
    async def start_game_session(self, user_id: int, guild_id: int, game_name: str, started_at: datetime.datetime) -> None:
        await self.start_game_sessions_batch([(user_id, guild_id, game_name, started_at)])

    async def start_game_sessions_batch(self, records: list[tuple[int, int, str, datetime.datetime]]) -> None:
        if not records:
            return
        uids = [r[0] for r in records]
        gids = [r[1] for r in records]
        gnames = [r[2] for r in records]
        started_ats = [to_naive_utc(r[3]) for r in records]
        async with self.pool.acquire() as conn:
            await conn.execute("""
                INSERT INTO active_game_sessions (user_id, guild_id, game_name, started_at)
                SELECT * FROM UNNEST($1::bigint[], $2::bigint[], $3::text[], $4::timestamp[])
                ON CONFLICT(user_id, guild_id, game_name) DO UPDATE SET started_at = EXCLUDED.started_at
            """, uids, gids, gnames, started_ats)

    async def end_game_session(self, user_id: int, guild_id: int, game_name: str):
        ended = await self.end_game_sessions_batch([(user_id, guild_id, game_name)])
        return ended.get((user_id, guild_id, game_name))

    async def end_game_sessions_batch(
        self, keys: list[tuple[int, int, str]]
    ) -> dict[tuple[int, int, str], datetime.datetime]:
        """Delete multiple active_game_sessions in a single UNNEST query and return their start times."""
        if not keys:
            return {}
        uids = [k[0] for k in keys]
        gids = [k[1] for k in keys]
        gnames = [k[2] for k in keys]
        async with self.pool.acquire() as conn:
            rows = await conn.fetch(
                """
                DELETE FROM active_game_sessions AS a
                USING UNNEST($1::bigint[], $2::bigint[], $3::text[]) AS t(user_id, guild_id, game_name)
                WHERE a.user_id = t.user_id AND a.guild_id = t.guild_id AND a.game_name = t.game_name
                RETURNING a.user_id, a.guild_id, a.game_name, a.started_at
                """,
                uids,
                gids,
                gnames,
            )
            return {(r["user_id"], r["guild_id"], r["game_name"]): r["started_at"] for r in rows}

    async def get_active_game_sessions(self) -> dict[tuple[int, int, str], datetime.datetime]:
        async with self.pool.acquire() as conn:
            rows = await conn.fetch("SELECT user_id, guild_id, game_name, started_at FROM active_game_sessions")
            return {(r["user_id"], r["guild_id"], r["game_name"]): r["started_at"] for r in rows}

    async def add_game_minutes(self, user_id: int, guild_id: int, game_name: str, minutes: float) -> None:
        await self.add_game_minutes_batch([(user_id, guild_id, game_name, minutes)])

    async def add_game_minutes_batch(self, records: list[tuple[int, int, str, float]]) -> None:
        """Persist multiple (user_id, guild_id, game_name, minutes) increments on one pooled connection."""
        if not records:
            return
        today = utc_today()
        now = to_naive_utc(utc_now())

        by_game: dict[tuple[int, int, str], float] = {}
        by_daily: dict[tuple[int, int], float] = {}
        for uid, gid, game_name, mins in records:
            gk = (uid, gid, game_name)
            by_game[gk] = by_game.get(gk, 0.0) + mins
            dk = (uid, gid)
            by_daily[dk] = by_daily.get(dk, 0.0) + mins

        g_uids = [k[0] for k in by_game]
        g_gids = [k[1] for k in by_game]
        g_names = [k[2] for k in by_game]
        g_nows = [now] * len(by_game)
        g_mins = list(by_game.values())
        g_dates = [today] * len(by_game)

        d_uids = [k[0] for k in by_daily]
        d_gids = [k[1] for k in by_daily]
        d_cids = [0] * len(by_daily)
        d_dates = [today] * len(by_daily)
        d_mins = list(by_daily.values())

        async with self.pool.acquire() as conn:
            await conn.execute("""
                INSERT INTO game_activity (user_id, guild_id, role_name, last_played, total_minutes)
                SELECT * FROM UNNEST($1::bigint[], $2::bigint[], $3::text[], $4::timestamp[], $5::real[])
                ON CONFLICT(user_id, guild_id, role_name) DO UPDATE SET
                    last_played = EXCLUDED.last_played,
                    total_minutes = game_activity.total_minutes + EXCLUDED.total_minutes
            """, g_uids, g_gids, g_names, g_nows, g_mins)
            await conn.execute("""
                INSERT INTO daily_stats (user_id, guild_id, channel_id, date, game_minutes)
                SELECT * FROM UNNEST($1::bigint[], $2::bigint[], $3::bigint[], $4::date[], $5::real[])
                ON CONFLICT(user_id, guild_id, channel_id, date) DO UPDATE SET
                    game_minutes = daily_stats.game_minutes + EXCLUDED.game_minutes
            """, d_uids, d_gids, d_cids, d_dates, d_mins)
            await conn.execute("""
                INSERT INTO daily_game_stats (user_id, guild_id, game_name, date, minutes)
                SELECT * FROM UNNEST($1::bigint[], $2::bigint[], $3::text[], $4::date[], $5::real[])
                ON CONFLICT(user_id, guild_id, game_name, date) DO UPDATE SET
                    minutes = daily_game_stats.minutes + EXCLUDED.minutes
            """, g_uids, g_gids, g_names, g_dates, g_mins)
        for gid in {k[1] for k in by_daily}:
            self._notify_domain_mutated("activity", gid)
            self._notify_domain_mutated("games", gid)
            self._notify_domain_mutated("elites", gid)

    async def get_game_stats_report(self, guild_id: int, timeframe: str = "alltime", limit: int | None = None):
        tf = timeframe.lower()
        if tf not in ("monthly", "alltime"):
            raise ValueError(f"Unsupported game stats timeframe: {timeframe!r}")
        if limit is not None and limit <= 0:
            raise ValueError(f"Game stats limit must be positive, got {limit!r}")
        limit_clause = f" LIMIT {limit}" if limit is not None else ""
        async with self.pool.acquire() as conn:
            if tf == "monthly":
                cutoff = utc_today() - datetime.timedelta(days=30)
                return await conn.fetch(f"""
                    SELECT game_name as display_name, COUNT(DISTINCT user_id) as user_count, SUM(minutes) as total_minutes
                    FROM daily_game_stats WHERE guild_id = $1 AND date >= $2
                    GROUP BY game_name HAVING SUM(minutes) > 0 ORDER BY total_minutes DESC{limit_clause}
                """, guild_id, cutoff)
            return await conn.fetch(f"""
                SELECT role_name as display_name, COUNT(DISTINCT user_id) as user_count, SUM(total_minutes) as total_minutes
                FROM game_activity WHERE guild_id = $1 AND total_minutes > 0
                GROUP BY role_name ORDER BY total_minutes DESC{limit_clause}
            """, guild_id)

    async def get_all_game_players(self, guild_id: int, limit_per_game: int | None = None):
        """Return per-game player breakdowns ordered by game and playtime."""
        if limit_per_game is not None:
            limit_per_game = require_positive_int(limit_per_game, "limit_per_game")
        async with self.pool.acquire() as conn:
            if limit_per_game is not None:
                return await conn.fetch("""
                    SELECT role_name, user_id, total_minutes, last_played
                    FROM (
                        SELECT role_name, user_id, total_minutes, last_played,
                               ROW_NUMBER() OVER (PARTITION BY role_name ORDER BY total_minutes DESC) AS rn
                        FROM game_activity
                        WHERE guild_id = $1 AND total_minutes > 0
                    ) ranked
                    WHERE rn <= $2
                    ORDER BY role_name ASC, total_minutes DESC
                """, guild_id, limit_per_game)
            return await conn.fetch("""
                SELECT role_name, user_id, total_minutes, last_played
                FROM game_activity
                WHERE guild_id = $1 AND total_minutes > 0
                ORDER BY role_name ASC, total_minutes DESC
            """, guild_id)

    async def update_game_activity(self, user_id: int, guild_id: int, role_name: str, bot_assigned: bool = False) -> None:
        await self.update_game_activities_batch([(user_id, guild_id, role_name, bot_assigned)])

    async def update_game_activities_batch(self, records: list[tuple[int, int, str, bool]]) -> None:
        if not records:
            return
        now = to_naive_utc(utc_now())
        uids = [r[0] for r in records]
        gids = [r[1] for r in records]
        role_names = [r[2] for r in records]
        nows = [now] * len(records)
        bot_flags = [1 if r[3] else 0 for r in records]
        async with self.pool.acquire() as conn:
            await conn.execute("""
                INSERT INTO game_activity (user_id, guild_id, role_name, last_played, bot_assigned)
                SELECT * FROM UNNEST($1::bigint[], $2::bigint[], $3::text[], $4::timestamp[], $5::integer[])
                ON CONFLICT(user_id, guild_id, role_name) DO UPDATE SET
                    last_played = EXCLUDED.last_played,
                    bot_assigned = EXCLUDED.bot_assigned
            """, uids, gids, role_names, nows, bot_flags)

    async def get_inactive_games(self, guild_id: int, days: int) -> list[tuple[int, str]]:
        days = require_positive_int(days, "days")
        cutoff = to_naive_utc(utc_now() - datetime.timedelta(days=days))
        async with self.pool.acquire() as conn:
            rows = await conn.fetch("""
                SELECT user_id, role_name FROM game_activity
                WHERE guild_id = $1 AND last_played < $2 AND bot_assigned = 1
            """, guild_id, cutoff)
            return [(r["user_id"], r["role_name"]) for r in rows]

    async def clear_bot_assigned_batch(self, records: list[tuple[int, int, str]]) -> None:
        """Clear bot_assigned flag after inactive game role removal while preserving lifetime playtime."""
        if not records:
            return
        async with self.pool.acquire() as conn:
            await conn.executemany(
                "UPDATE game_activity SET bot_assigned = 0 WHERE user_id = $1 AND guild_id = $2 AND role_name = $3",
                records,
            )

