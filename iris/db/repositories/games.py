"""Repository for game tracking, sessions, and player roles."""

import datetime

from iris.db.base import BaseRepository
from iris.utils import to_naive_utc, utc_now, utc_today


class GamesRepository(BaseRepository):
    async def start_game_session(self, user_id: int, guild_id: int, game_name: str, started_at) -> None:
        started_at = to_naive_utc(started_at)
        async with self.pool.acquire() as conn:
            await conn.execute("""
                INSERT INTO active_game_sessions (user_id, guild_id, game_name, started_at)
                VALUES ($1, $2, $3, $4)
                ON CONFLICT(user_id, guild_id, game_name) DO UPDATE SET started_at = EXCLUDED.started_at
            """, user_id, guild_id, game_name, started_at)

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
                INSERT INTO game_activity (user_id, guild_id, role_name, last_played, total_minutes)
                VALUES ($1, $2, $3, $4, $5)
                ON CONFLICT(user_id, guild_id, role_name) DO UPDATE SET
                    total_minutes = game_activity.total_minutes + EXCLUDED.total_minutes
            """, user_id, guild_id, game_name, now, minutes)

            await conn.execute("""
                INSERT INTO daily_stats (user_id, guild_id, channel_id, date, game_minutes)
                VALUES ($1, $2, 0, $3, $4)
                ON CONFLICT(user_id, guild_id, channel_id, date) DO UPDATE SET
                    game_minutes = daily_stats.game_minutes + EXCLUDED.game_minutes
            """, user_id, guild_id, today, minutes)

            await conn.execute("""
                INSERT INTO daily_game_stats (user_id, guild_id, game_name, date, minutes)
                VALUES ($1, $2, $3, $4, $5)
                ON CONFLICT(user_id, guild_id, game_name, date) DO UPDATE SET
                    minutes = daily_game_stats.minutes + EXCLUDED.minutes
            """, user_id, guild_id, game_name, today, minutes)

    async def get_game_stats_report(self, guild_id: int, timeframe: str = "alltime"):
        async with self.pool.acquire() as conn:
            if timeframe == "monthly":
                cutoff = utc_today() - datetime.timedelta(days=30)
                return await conn.fetch("""
                    SELECT game_name as display_name, COUNT(DISTINCT user_id) as user_count, SUM(minutes) as total_minutes
                    FROM daily_game_stats WHERE guild_id = $1 AND date >= $2
                    GROUP BY game_name ORDER BY total_minutes DESC
                """, guild_id, cutoff)
            return await conn.fetch("""
                SELECT role_name as display_name, COUNT(DISTINCT user_id) as user_count, SUM(total_minutes) as total_minutes
                FROM game_activity WHERE guild_id = $1
                GROUP BY role_name ORDER BY total_minutes DESC
            """, guild_id)

    async def get_game_top_players(self, guild_id: int, game_name: str):
        async with self.pool.acquire() as conn:
            return await conn.fetch("""
                SELECT user_id, total_minutes, last_played
                FROM game_activity
                WHERE guild_id = $1 AND role_name = $2
                ORDER BY total_minutes DESC
            """, guild_id, game_name)

    async def get_all_unique_games(self, guild_id: int) -> list[str]:
        async with self.pool.acquire() as conn:
            rows = await conn.fetch("""
                SELECT DISTINCT role_name FROM game_activity
                WHERE guild_id = $1 ORDER BY role_name ASC
            """, guild_id)
            return [r["role_name"] for r in rows]

    async def get_tracked_games(self, guild_id: int) -> dict[str, str]:
        async with self.pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT game_substring, role_suffix FROM tracked_games WHERE guild_id = $1",
                guild_id,
            )
            return {r["game_substring"]: r["role_suffix"] for r in rows}

    async def add_tracked_game(self, guild_id: int, substring: str, suffix: str) -> None:
        async with self.pool.acquire() as conn:
            await conn.execute("""
                INSERT INTO tracked_games (guild_id, game_substring, role_suffix) VALUES ($1, $2, $3)
                ON CONFLICT(guild_id, game_substring) DO UPDATE SET role_suffix = EXCLUDED.role_suffix
            """, guild_id, substring, suffix)

    async def add_tracked_games_batch(self, guild_id: int, games: dict[str, str]) -> None:
        if not games:
            return
        records = [(guild_id, sub, suf) for sub, suf in games.items()]
        async with self.pool.acquire() as conn:
            await conn.executemany("""
                INSERT INTO tracked_games (guild_id, game_substring, role_suffix) VALUES ($1, $2, $3)
                ON CONFLICT(guild_id, game_substring) DO UPDATE SET role_suffix = EXCLUDED.role_suffix
            """, records)

    async def remove_tracked_game(self, guild_id: int, substring: str) -> None:
        async with self.pool.acquire() as conn:
            await conn.execute(
                "DELETE FROM tracked_games WHERE guild_id = $1 AND game_substring = $2",
                guild_id,
                substring,
            )

    async def update_game_activity(self, user_id: int, guild_id: int, role_name: str, bot_assigned: bool = False) -> None:
        now = to_naive_utc(utc_now())
        async with self.pool.acquire() as conn:
            await conn.execute("""
                INSERT INTO game_activity (user_id, guild_id, role_name, last_played, bot_assigned)
                VALUES ($1, $2, $3, $4, $5)
                ON CONFLICT(user_id, guild_id, role_name) DO UPDATE SET
                    last_played = EXCLUDED.last_played,
                    bot_assigned = EXCLUDED.bot_assigned
            """, user_id, guild_id, role_name, now, 1 if bot_assigned else 0)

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

    async def get_user_top_games(self, user_id: int, guild_id: int, limit: int = 3):
        async with self.pool.acquire() as conn:
            return await conn.fetch("""
                SELECT role_name as name, total_minutes as minutes
                FROM game_activity
                WHERE user_id = $1 AND guild_id = $2
                ORDER BY total_minutes DESC LIMIT $3
            """, user_id, guild_id, limit)

