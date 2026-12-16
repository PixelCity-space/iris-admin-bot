"""Repository for persistent reaction-role and button-role menu message state."""

from iris.db.base import BaseRepository


class ReactionRolesRepository(BaseRepository):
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

    async def delete_reaction_role_message(self, guild_id: int, identifier: str) -> None:
        async with self.pool.acquire() as conn:
            await conn.execute(
                "DELETE FROM reaction_role_messages WHERE guild_id = $1 AND identifier = $2",
                guild_id,
                identifier,
            )

