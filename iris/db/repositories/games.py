"""Repository for game tracking, sessions, and player roles."""

import datetime

from iris.db.base import BaseRepository
from iris.utils import to_naive_utc, utc_now, utc_today


class GamesRepository(BaseRepository):
    async def start_game_session(self, user_id: int, guild_id: int, game_name: str, started_at) -> None:
        await self.start_game_sessions_batch([(user_id, guild_id, game_name, started_at)])

    async def start_game_sessions_batch(self, records: list[tuple[int, int, str, object]]) -> None:
        if not records:
            return
        normalized = [(uid, gid, gname, to_naive_utc(started_at)) for (uid, gid, gname, started_at) in records]
        async with self.pool.acquire() as conn:
            await conn.executemany("""
                INSERT INTO active_game_sessions (user_id, guild_id, game_name, started_at)
                VALUES ($1, $2, $3, $4)
                ON CONFLICT(user_id, guild_id, game_name) DO UPDATE SET started_at = EXCLUDED.started_at
            """, normalized)

    async def end_game_session(self, user_id: int, guild_id: int, game_name: str):
        async with self.pool.acquire() as conn:
            row = await conn.fetchrow(
                """
                DELETE FROM active_game_sessions
                WHERE user_id = $1 AND guild_id = $2 AND game_name = $3
                RETURNING started_at
                """,
                user_id,
                guild_id,
                game_name,
            )
            return row["started_at"] if row else None

    async def get_active_game_sessions(self) -> dict[tuple[int, int, str], datetime.datetime]:
        async with self.pool.acquire() as conn:
            rows = await conn.fetch("SELECT user_id, guild_id, game_name, started_at FROM active_game_sessions")
            return {(r["user_id"], r["guild_id"], r["game_name"]): r["started_at"] for r in rows}

    async def add_game_minutes(self, user_id: int, guild_id: int, game_name: str, minutes: float) -> None:
        today = utc_today()
        now = to_naive_utc(utc_now())
        async with self.pool.acquire() as conn:
            await conn.execute("""
                WITH ga AS (
                    INSERT INTO game_activity (user_id, guild_id, role_name, last_played, total_minutes)
                    VALUES ($1, $2, $3, $4, $5)
                    ON CONFLICT(user_id, guild_id, role_name) DO UPDATE SET
                        last_played = EXCLUDED.last_played,
                        total_minutes = game_activity.total_minutes + EXCLUDED.total_minutes
                ),
                ds AS (
                    INSERT INTO daily_stats (user_id, guild_id, channel_id, date, game_minutes)
                    VALUES ($1, $2, 0, $6, $5)
                    ON CONFLICT(user_id, guild_id, channel_id, date) DO UPDATE SET
                        game_minutes = daily_stats.game_minutes + EXCLUDED.game_minutes
                ),
                dgs AS (
                    INSERT INTO daily_game_stats (user_id, guild_id, game_name, date, minutes)
                    VALUES ($1, $2, $3, $6, $5)
                    ON CONFLICT(user_id, guild_id, game_name, date) DO UPDATE SET
                        minutes = daily_game_stats.minutes + EXCLUDED.minutes
                )
                SELECT 1
            """, user_id, guild_id, game_name, now, minutes, today)

    async def get_game_stats_report(self, guild_id: int, timeframe: str = "alltime", limit: int | None = None):
        limit_clause = f" LIMIT {int(limit)}" if limit is not None and limit > 0 else ""
        async with self.pool.acquire() as conn:
            if timeframe == "monthly":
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

    async def get_all_game_players(self, guild_id: int):
        """Return per-game player breakdowns ordered by game and playtime."""
        async with self.pool.acquire() as conn:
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
        params = [(uid, gid, role_name, now, 1 if bot_assigned else 0) for (uid, gid, role_name, bot_assigned) in records]
        async with self.pool.acquire() as conn:
            await conn.executemany("""
                INSERT INTO game_activity (user_id, guild_id, role_name, last_played, bot_assigned)
                VALUES ($1, $2, $3, $4, $5)
                ON CONFLICT(user_id, guild_id, role_name) DO UPDATE SET
                    last_played = EXCLUDED.last_played,
                    bot_assigned = EXCLUDED.bot_assigned
            """, params)

    async def get_inactive_games(self, guild_id: int, days: int) -> list[tuple[int, str]]:
        cutoff = to_naive_utc(utc_now() - datetime.timedelta(days=days))
        async with self.pool.acquire() as conn:
            rows = await conn.fetch("""
                SELECT user_id, role_name FROM game_activity
                WHERE guild_id = $1 AND last_played < $2 AND bot_assigned = 1
            """, guild_id, cutoff)
            return [(r["user_id"], r["role_name"]) for r in rows]

    async def remove_game_activity(self, user_id: int, guild_id: int, role_name: str) -> None:
        async with self.pool.acquire() as conn:
            await conn.execute(
                "DELETE FROM game_activity WHERE user_id = $1 AND guild_id = $2 AND role_name = $3",
                user_id,
                guild_id,
                role_name,
            )

    async def remove_game_activities_batch(self, records: list[tuple[int, int, str]]) -> None:
        """Batch-delete inactive game_activity rows."""
        if not records:
            return
        async with self.pool.acquire() as conn:
            await conn.executemany(
                "DELETE FROM game_activity WHERE user_id = $1 AND guild_id = $2 AND role_name = $3",
                records,
            )

    async def get_user_top_games(self, user_id: int, guild_id: int, limit: int = 3):
        async with self.pool.acquire() as conn:
            return await conn.fetch("""
                SELECT role_name as name, total_minutes as minutes
                FROM game_activity
                WHERE user_id = $1 AND guild_id = $2 AND total_minutes > 0
                ORDER BY total_minutes DESC LIMIT $3
            """, user_id, guild_id, limit)

