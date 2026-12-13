"""Repository for weekly Elite standings, wins, and reaction-role message state."""

from iris.config import Config
from iris.db.base import BaseRepository


class ElitesRepository(BaseRepository):
    async def get_reaction_role_message(self, guild_id: int, identifier: str) -> tuple[int, int] | None:
        async with self.pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT channel_id, message_id FROM reaction_role_messages WHERE guild_id = $1 AND identifier = $2",
                guild_id,
                identifier,
            )
            return (row["channel_id"], row["message_id"]) if row else None

    async def save_reaction_role_message(self, guild_id: int, identifier: str, channel_id: int, message_id: int) -> None:
        async with self.pool.acquire() as conn:
            await conn.execute("""
                INSERT INTO reaction_role_messages (guild_id, identifier, channel_id, message_id)
                VALUES ($1, $2, $3, $4)
                ON CONFLICT(guild_id, identifier) DO UPDATE SET
                    channel_id = EXCLUDED.channel_id,
                    message_id = EXCLUDED.message_id
            """, guild_id, identifier, channel_id, message_id)

    async def get_weekly_elite_stats(self, guild_id: int, start_date, end_date) -> dict:
        min_variety = Config.VARIETY_MIN_MINUTES
        async with self.pool.acquire() as conn:
            daily_rows = await conn.fetch(
                """
                SELECT user_id,
                       COALESCE(SUM(spotify_minutes), 0) AS spotify,
                       COALESCE(SUM(game_minutes), 0) AS gamer_total,
                       COALESCE(SUM(stream_minutes), 0) AS streamer,
                       COALESCE(SUM(media_count), 0) AS media
                FROM daily_stats
                WHERE guild_id = $1 AND date >= $2 AND date <= $3
                GROUP BY user_id
                """,
                guild_id,
                start_date,
                end_date,
            )
            variety = await conn.fetch(
                "SELECT user_id, COUNT(DISTINCT game_name) as variety FROM daily_game_stats "
                "WHERE guild_id = $1 AND date >= $2 AND date <= $3 AND minutes >= $4 "
                "GROUP BY user_id ORDER BY variety DESC LIMIT 50",
                guild_id,
                start_date,
                end_date,
                min_variety,
            )

        def _top_by(metric: str) -> list[tuple[int, float | int]]:
            ranked = sorted(
                ((r["user_id"], r[metric]) for r in daily_rows),
                key=lambda item: item[1],
                reverse=True,
            )
            return ranked[:50]

        return {
            "spotify": _top_by("spotify"),
            "gamer_total": _top_by("gamer_total"),
            "gamer_variety": variety,
            "streamer": _top_by("streamer"),
            "media": _top_by("media"),
        }

    async def log_elite_win(self, user_id: int, guild_id: int, category: str, win_date) -> None:
        async with self.pool.acquire() as conn:
            await conn.execute(
                "INSERT INTO elite_history (user_id, guild_id, category, win_date) VALUES ($1, $2, $3, $4)",
                user_id, guild_id, category, win_date,
            )

    async def get_last_elites(self, guild_id: int) -> dict[str, int]:
        async with self.pool.acquire() as conn:
            rows = await conn.fetch("""
                WITH last_date AS (SELECT MAX(win_date) FROM elite_history WHERE guild_id = $1)
                SELECT category, user_id FROM elite_history
                WHERE guild_id = $1 AND win_date = (SELECT * FROM last_date)
            """, guild_id)
            return {r["category"]: r["user_id"] for r in rows}

    async def get_last_elites_run_date(self, guild_id: int):
        async with self.pool.acquire() as conn:
            return await conn.fetchval("SELECT MAX(win_date) FROM elite_history WHERE guild_id = $1", guild_id)

    async def get_elite_wins(self, user_id: int, guild_id: int) -> dict[str, int]:
        async with self.pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT category, COUNT(*) as count FROM elite_history WHERE user_id = $1 AND guild_id = $2 GROUP BY category",
                user_id, guild_id,
            )
            return {r["category"]: r["count"] for r in rows}

    async def get_elite_log_summary(self, guild_id: int):
        async with self.pool.acquire() as conn:
            return await conn.fetch("""
                SELECT user_id, category, COUNT(*) as wins FROM elite_history
                WHERE guild_id = $1 GROUP BY user_id, category ORDER BY wins DESC
            """, guild_id)

    async def get_user_weekly_elite_stats(self, user_id: int, guild_id: int, start_date, end_date) -> dict:
        min_variety = Config.VARIETY_MIN_MINUTES
        async with self.pool.acquire() as conn:
            row = await conn.fetchrow("""
                SELECT SUM(spotify_minutes) as spotify, SUM(game_minutes) as game_total,
                       SUM(stream_minutes) as streamer, SUM(media_count) as media
                FROM daily_stats WHERE user_id = $1 AND guild_id = $2 AND date >= $3 AND date <= $4
            """, user_id, guild_id, start_date, end_date)

            variety = await conn.fetchval("""
                SELECT COUNT(DISTINCT game_name) FROM daily_game_stats
                WHERE user_id = $1 AND guild_id = $2 AND date >= $3 AND date <= $4 AND minutes >= $5
            """, user_id, guild_id, start_date, end_date, min_variety)

            return {
                "spotify": (row["spotify"] or 0) if row else 0,
                "gamer_total": (row["game_total"] or 0) if row else 0,
                "gamer_variety": variety or 0,
                "streamer": (row["streamer"] or 0) if row else 0,
                "media": (row["media"] or 0) if row else 0,
            }

