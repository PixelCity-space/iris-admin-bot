"""Repository for persisted Discord guild, member, channel/thread, and role metadata."""

import datetime
import json
from typing import Any

from iris.db.base import BaseRepository, require_positive_int
from iris.utils import to_naive_utc, utc_now

_UPSERT_GUILD_SQL = """
    INSERT INTO guild_metadata (guild_id, name, icon_url, member_count, updated_at)
    VALUES ($1, $2, $3, $4, $5)
    ON CONFLICT(guild_id) DO UPDATE SET
        name = EXCLUDED.name,
        icon_url = EXCLUDED.icon_url,
        member_count = EXCLUDED.member_count,
        updated_at = EXCLUDED.updated_at
"""

_UPSERT_MEMBERS_UNNEST_SQL = """
    INSERT INTO guild_members (
        user_id, guild_id, username, display_name, avatar_url,
        is_bot, in_guild, role_ids_json, joined_at, updated_at
    )
    SELECT * FROM UNNEST(
        $1::bigint[], $2::bigint[], $3::text[], $4::text[], $5::text[],
        $6::boolean[], $7::boolean[], $8::text[], $9::timestamp[], $10::timestamp[]
    )
    ON CONFLICT(user_id, guild_id) DO UPDATE SET
        username = EXCLUDED.username,
        display_name = EXCLUDED.display_name,
        avatar_url = EXCLUDED.avatar_url,
        is_bot = EXCLUDED.is_bot,
        in_guild = EXCLUDED.in_guild,
        role_ids_json = EXCLUDED.role_ids_json,
        joined_at = COALESCE(EXCLUDED.joined_at, guild_members.joined_at),
        updated_at = EXCLUDED.updated_at
"""

_UPSERT_CHANNELS_UNNEST_SQL = """
    INSERT INTO guild_channels (
        channel_id, guild_id, name, channel_type, parent_id,
        category_id, category_name, position, is_deleted, updated_at
    )
    SELECT * FROM UNNEST(
        $1::bigint[], $2::bigint[], $3::text[], $4::text[], $5::bigint[],
        $6::bigint[], $7::text[], $8::integer[], $9::boolean[], $10::timestamp[]
    )
    ON CONFLICT(channel_id) DO UPDATE SET
        guild_id = EXCLUDED.guild_id,
        name = EXCLUDED.name,
        channel_type = EXCLUDED.channel_type,
        parent_id = EXCLUDED.parent_id,
        category_id = EXCLUDED.category_id,
        category_name = EXCLUDED.category_name,
        position = EXCLUDED.position,
        is_deleted = EXCLUDED.is_deleted,
        updated_at = EXCLUDED.updated_at
"""

_UPSERT_ROLES_UNNEST_SQL = """
    INSERT INTO guild_roles (
        role_id, guild_id, name, color, position, is_managed, is_deleted, updated_at
    )
    SELECT * FROM UNNEST(
        $1::bigint[], $2::bigint[], $3::text[], $4::integer[], $5::integer[],
        $6::boolean[], $7::boolean[], $8::timestamp[]
    )
    ON CONFLICT(role_id) DO UPDATE SET
        guild_id = EXCLUDED.guild_id,
        name = EXCLUDED.name,
        color = EXCLUDED.color,
        position = EXCLUDED.position,
        is_managed = EXCLUDED.is_managed,
        is_deleted = EXCLUDED.is_deleted,
        updated_at = EXCLUDED.updated_at
"""


class MetadataRepository(BaseRepository):
    """Persists and queries Discord guild, member, channel/thread, and role metadata."""

    async def upsert_guild(
        self,
        guild_id: int,
        name: str,
        icon_url: str | None,
        member_count: int,
    ) -> None:
        guild_id = require_positive_int(guild_id, "guild_id")
        now = to_naive_utc(utc_now())
        async with self.pool.acquire() as conn:
            await conn.execute(_UPSERT_GUILD_SQL, guild_id, name, icon_url, member_count, now)

    async def upsert_member(
        self,
        user_id: int,
        guild_id: int,
        username: str,
        display_name: str,
        avatar_url: str | None,
        is_bot: bool,
        role_ids: list[int],
        joined_at: datetime.datetime | None,
    ) -> None:
        user_id = require_positive_int(user_id, "user_id")
        guild_id = require_positive_int(guild_id, "guild_id")
        now = to_naive_utc(utc_now())
        joined_naive = to_naive_utc(joined_at)
        roles_json = json.dumps(role_ids)
        async with self.pool.acquire() as conn:
            await conn.execute(
                _UPSERT_MEMBERS_UNNEST_SQL,
                [user_id],
                [guild_id],
                [username],
                [display_name],
                [avatar_url],
                [is_bot],
                [True],
                [roles_json],
                [joined_naive],
                [now],
            )

    async def mark_member_left(self, user_id: int, guild_id: int) -> None:
        user_id = require_positive_int(user_id, "user_id")
        guild_id = require_positive_int(guild_id, "guild_id")
        now = to_naive_utc(utc_now())
        async with self.pool.acquire() as conn:
            await conn.execute(
                """
                UPDATE guild_members
                SET in_guild = FALSE, updated_at = $3
                WHERE user_id = $1 AND guild_id = $2
                """,
                user_id,
                guild_id,
                now,
            )

    async def upsert_channel(
        self,
        channel_id: int,
        guild_id: int,
        name: str,
        channel_type: str,
        parent_id: int | None,
        category_id: int | None,
        category_name: str | None,
        position: int,
    ) -> None:
        channel_id = require_positive_int(channel_id, "channel_id")
        guild_id = require_positive_int(guild_id, "guild_id")
        now = to_naive_utc(utc_now())
        async with self.pool.acquire() as conn:
            await conn.execute(
                _UPSERT_CHANNELS_UNNEST_SQL,
                [channel_id],
                [guild_id],
                [name],
                [channel_type],
                [parent_id],
                [category_id],
                [category_name],
                [position],
                [False],
                [now],
            )

    async def mark_channel_deleted(self, channel_id: int, guild_id: int) -> None:
        channel_id = require_positive_int(channel_id, "channel_id")
        guild_id = require_positive_int(guild_id, "guild_id")
        now = to_naive_utc(utc_now())
        async with self.pool.acquire() as conn:
            await conn.execute(
                """
                UPDATE guild_channels
                SET is_deleted = TRUE, updated_at = $2
                WHERE channel_id = $1
                """,
                channel_id,
                now,
            )

    async def upsert_role(
        self,
        role_id: int,
        guild_id: int,
        name: str,
        color: int,
        position: int,
        is_managed: bool,
    ) -> None:
        role_id = require_positive_int(role_id, "role_id")
        guild_id = require_positive_int(guild_id, "guild_id")
        now = to_naive_utc(utc_now())
        async with self.pool.acquire() as conn:
            await conn.execute(
                _UPSERT_ROLES_UNNEST_SQL,
                [role_id],
                [guild_id],
                [name],
                [color],
                [position],
                [is_managed],
                [False],
                [now],
            )

    async def mark_role_deleted(self, role_id: int, guild_id: int) -> None:
        role_id = require_positive_int(role_id, "role_id")
        guild_id = require_positive_int(guild_id, "guild_id")
        now = to_naive_utc(utc_now())
        async with self.pool.acquire() as conn:
            await conn.execute(
                """
                UPDATE guild_roles
                SET is_deleted = TRUE, updated_at = $2
                WHERE role_id = $1
                """,
                role_id,
                now,
            )

    async def sync_guild_snapshot(
        self,
        guild_id: int,
        name: str,
        icon_url: str | None,
        member_count: int,
        member_records: list[tuple[int, str, str, str | None, bool, list[int], datetime.datetime | None]],
        channel_records: list[tuple[int, str, str, int | None, int | None, str | None, int]],
        role_records: list[tuple[int, str, int, int, bool]],
    ) -> None:
        """Atomically reconcile full guild metadata, members, channels/threads, and roles."""
        guild_id = require_positive_int(guild_id, "guild_id")
        now = to_naive_utc(utc_now())

        async with self.pool.acquire() as conn:
            async with conn.transaction():
                await conn.execute(_UPSERT_GUILD_SQL, guild_id, name, icon_url, member_count, now)

                if member_records:
                    m_count = len(member_records)
                    await conn.execute(
                        _UPSERT_MEMBERS_UNNEST_SQL,
                        [r[0] for r in member_records],
                        [guild_id] * m_count,
                        [r[1] for r in member_records],
                        [r[2] for r in member_records],
                        [r[3] for r in member_records],
                        [r[4] for r in member_records],
                        [True] * m_count,
                        [json.dumps(r[5]) for r in member_records],
                        [to_naive_utc(r[6]) for r in member_records],
                        [now] * m_count,
                    )
                    await conn.execute(
                        """
                        UPDATE guild_members
                        SET in_guild = FALSE, updated_at = $2
                        WHERE guild_id = $1 AND in_guild = TRUE AND NOT (user_id = ANY($3::bigint[]))
                        """,
                        guild_id,
                        now,
                        [r[0] for r in member_records],
                    )
                else:
                    await conn.execute(
                        "UPDATE guild_members SET in_guild = FALSE, updated_at = $2 WHERE guild_id = $1 AND in_guild = TRUE",
                        guild_id,
                        now,
                    )

                if channel_records:
                    c_count = len(channel_records)
                    await conn.execute(
                        _UPSERT_CHANNELS_UNNEST_SQL,
                        [r[0] for r in channel_records],
                        [guild_id] * c_count,
                        [r[1] for r in channel_records],
                        [r[2] for r in channel_records],
                        [r[3] for r in channel_records],
                        [r[4] for r in channel_records],
                        [r[5] for r in channel_records],
                        [r[6] for r in channel_records],
                        [False] * c_count,
                        [now] * c_count,
                    )
                    await conn.execute(
                        """
                        UPDATE guild_channels
                        SET is_deleted = TRUE, updated_at = $2
                        WHERE guild_id = $1 AND is_deleted = FALSE AND NOT (channel_id = ANY($3::bigint[]))
                        """,
                        guild_id,
                        now,
                        [r[0] for r in channel_records],
                    )
                else:
                    await conn.execute(
                        "UPDATE guild_channels SET is_deleted = TRUE, updated_at = $2 WHERE guild_id = $1 AND is_deleted = FALSE",
                        guild_id,
                        now,
                    )

                if role_records:
                    r_count = len(role_records)
                    await conn.execute(
                        _UPSERT_ROLES_UNNEST_SQL,
                        [r[0] for r in role_records],
                        [guild_id] * r_count,
                        [r[1] for r in role_records],
                        [r[2] for r in role_records],
                        [r[3] for r in role_records],
                        [r[4] for r in role_records],
                        [False] * r_count,
                        [now] * r_count,
                    )
                    await conn.execute(
                        """
                        UPDATE guild_roles
                        SET is_deleted = TRUE, updated_at = $2
                        WHERE guild_id = $1 AND is_deleted = FALSE AND NOT (role_id = ANY($3::bigint[]))
                        """,
                        guild_id,
                        now,
                        [r[0] for r in role_records],
                    )
                else:
                    await conn.execute(
                        "UPDATE guild_roles SET is_deleted = TRUE, updated_at = $2 WHERE guild_id = $1 AND is_deleted = FALSE",
                        guild_id,
                        now,
                    )


    async def get_guild_metadata(self, guild_id: int) -> dict[str, Any] | None:
        guild_id = require_positive_int(guild_id, "guild_id")
        async with self.pool.acquire() as conn:
            row = await conn.fetchrow("SELECT * FROM guild_metadata WHERE guild_id = $1", guild_id)
            return dict(row) if row else None

    async def get_guild_members(
        self,
        guild_id: int,
        *,
        include_departed: bool = True,
        user_ids: list[int] | None = None,
    ) -> dict[int, dict[str, Any]]:
        guild_id = require_positive_int(guild_id, "guild_id")
        if user_ids is not None and not user_ids:
            return {}
        clauses = ["guild_id = $1"]
        params: list[Any] = [guild_id]
        if not include_departed:
            clauses.append("in_guild = TRUE")
        if user_ids is not None:
            params.append(list(user_ids))
            clauses.append(f"user_id = ANY(${len(params)}::bigint[])")
        sql = f"SELECT * FROM guild_members WHERE {' AND '.join(clauses)}"
        async with self.pool.acquire() as conn:
            rows = await conn.fetch(sql, *params)
        out: dict[int, dict[str, Any]] = {}
        for r in rows:
            item = dict(r)
            item["is_bot"] = bool(item["is_bot"])
            item["in_guild"] = bool(item["in_guild"])
            item["role_ids"] = json.loads(item.pop("role_ids_json", None) or "[]")
            out[int(item["user_id"])] = item
        return out

    async def get_guild_channels(
        self,
        guild_id: int,
        *,
        include_deleted: bool = True,
    ) -> dict[int, dict[str, Any]]:
        guild_id = require_positive_int(guild_id, "guild_id")
        where = "guild_id = $1" if include_deleted else "guild_id = $1 AND is_deleted = FALSE"
        async with self.pool.acquire() as conn:
            rows = await conn.fetch(
                f"SELECT * FROM guild_channels WHERE {where} ORDER BY position ASC, channel_id ASC",
                guild_id,
            )
        out: dict[int, dict[str, Any]] = {}
        for r in rows:
            item = dict(r)
            item["is_deleted"] = bool(item["is_deleted"])
            out[int(item["channel_id"])] = item
        return out

    async def get_guild_roles(
        self,
        guild_id: int,
        *,
        include_deleted: bool = True,
    ) -> dict[int, dict[str, Any]]:
        guild_id = require_positive_int(guild_id, "guild_id")
        where = "guild_id = $1" if include_deleted else "guild_id = $1 AND is_deleted = FALSE"
        async with self.pool.acquire() as conn:
            rows = await conn.fetch(
                f"SELECT * FROM guild_roles WHERE {where} ORDER BY position DESC, role_id ASC",
                guild_id,
            )
        out: dict[int, dict[str, Any]] = {}
        for r in rows:
            item = dict(r)
            item["is_managed"] = bool(item["is_managed"])
            item["is_deleted"] = bool(item["is_deleted"])
            out[int(item["role_id"])] = item
        return out

