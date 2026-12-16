"""Repository for weekly Elite standings and win history."""

import heapq

from iris.config import Config
from iris.db.base import BaseRepository


class ElitesRepository(BaseRepository):
    async def get_weekly_elite_stats(self, guild_id: int, start_date, end_date) -> dict:
        min_variety = Config.VARIETY_MIN_MINUTES
        async with self.pool.acquire() as conn:
            daily_rows = await conn.fetch(
                """
                SELECT user_id,
                       COALESCE(SUM(spotify_minutes), 0) AS spotify,
                       COALESCE(SUM(game_minutes), 0) AS gamer_total,
                       COALESCE(SUM(stream_minutes), 0) AS streamer,
                       COALESCE(SUM(media_count), 0) AS media,
                       COALESCE(SUM(points), 0) AS total_points
                FROM daily_stats
                WHERE guild_id = $1 AND date >= $2 AND date <= $3
                GROUP BY user_id
                """,
                guild_id,
                start_date,
                end_date,
            )
            variety = await conn.fetch(
                "SELECT user_id, COUNT(DISTINCT game_name) as variety, SUM(minutes) as total_mins "
                "FROM daily_game_stats "
                "WHERE guild_id = $1 AND date >= $2 AND date <= $3 AND minutes >= $4 "
                "GROUP BY user_id HAVING COUNT(DISTINCT game_name) > 0 "
                "ORDER BY variety DESC, total_mins DESC, user_id ASC LIMIT 50",
                guild_id,
                start_date,
                end_date,
                min_variety,
            )

        def _top_by(metric: str) -> list[tuple[int, float | int]]:
            eligible = (r for r in daily_rows if (r[metric] or 0) > 0)
            ranked = heapq.nlargest(
                50,
                eligible,
                key=lambda r: (r[metric], r["total_points"], -r["user_id"]),
            )
            return [(r["user_id"], r[metric]) for r in ranked]

        return {
            "spotify": _top_by("spotify"),
            "gamer_total": _top_by("gamer_total"),
            "gamer_variety": variety,
            "streamer": _top_by("streamer"),
            "media": _top_by("media"),
        }

    async def log_elite_wins_batch(self, records: list[tuple[int, int, str, object]]) -> None:
        """Batch-insert (user_id, guild_id, category, win_date) elite wins."""
        if not records:
            return
        async with self.pool.acquire() as conn:
            await conn.executemany(
                "INSERT INTO elite_history (user_id, guild_id, category, win_date) VALUES ($1, $2, $3, $4)",
                records,
            )
        for gid in {rec[1] for rec in records}:
            self._notify_domain_mutated("elites", gid)

    async def get_elite_wins_for_users(self, user_ids: list[int], guild_id: int) -> dict[int, int]:
        """Fetch total elite win counts for multiple users in one query."""
        if not user_ids:
            return {}
        async with self.pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT user_id, COUNT(*) as wins FROM elite_history "
                "WHERE guild_id = $1 AND user_id = ANY($2::bigint[]) GROUP BY user_id",
                guild_id,
                list(user_ids),
            )
            return {r["user_id"]: int(r["wins"]) for r in rows}

    async def get_last_elites(self, guild_id: int) -> dict[str, int]:
        async with self.pool.acquire() as conn:
            rows = await conn.fetch("""
                WITH last_date AS (SELECT MAX(win_date) FROM elite_history WHERE guild_id = $1)
                SELECT category, user_id FROM elite_history
                WHERE guild_id = $1 AND win_date = (SELECT * FROM last_date)
            """, guild_id)
            return {r["category"]: r["user_id"] for r in rows}

    async def record_elites_run_date(self, guild_id: int, run_date) -> None:
        async with self.pool.acquire() as conn:
            await conn.execute(
                """
                INSERT INTO elite_runs (guild_id, last_run_date)
                VALUES ($1, $2)
                ON CONFLICT(guild_id) DO UPDATE SET last_run_date = GREATEST(elite_runs.last_run_date, EXCLUDED.last_run_date)
                """,
                guild_id,
                run_date,
            )

    async def get_last_elites_run_date(self, guild_id: int):
        async with self.pool.acquire() as conn:
            return await conn.fetchval(
                """
                SELECT MAX(d) AS win_date FROM (
                    SELECT last_run_date AS d FROM elite_runs WHERE guild_id = $1
                    UNION ALL
                    SELECT MAX(win_date) AS d FROM elite_history WHERE guild_id = $1
                ) t
                """,
                guild_id,
            )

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

    async def get_elite_role_state(self, guild_id: int) -> dict[str, int]:
        """Return {category_key: role_id} for bot-managed elite roles in a guild."""
        async with self.pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT category_key, role_id FROM elite_role_state WHERE guild_id = $1",
                guild_id,
            )
            return {r["category_key"]: int(r["role_id"]) for r in rows}

    async def upsert_elite_role_states_batch(self, guild_id: int, states: dict[str, int]) -> None:
        """Persist {category_key: role_id} mappings for bot-managed elite roles."""
        if not states:
            return
        records = [(guild_id, key, rid) for key, rid in states.items()]
        async with self.pool.acquire() as conn:
            await conn.executemany(
                """
                INSERT INTO elite_role_state (guild_id, category_key, role_id)
                VALUES ($1, $2, $3)
                ON CONFLICT(guild_id, category_key) DO UPDATE SET role_id = EXCLUDED.role_id
                """,
                records,
            )

    async def delete_elite_role_states_batch(self, guild_id: int, category_keys: list[str]) -> None:
        """Remove retired category_key entries from elite_role_state."""
        if not category_keys:
            return
        async with self.pool.acquire() as conn:
            await conn.execute(
                "DELETE FROM elite_role_state WHERE guild_id = $1 AND category_key = ANY($2::text[])",
                guild_id,
                list(category_keys),
            )

