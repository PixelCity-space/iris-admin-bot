"""Synchronizes Discord guild, member, channel/thread, and role metadata to PostgreSQL."""

import datetime

from iris.config import log
from iris.discord.checks import is_tracked_guild


def _avatar_url(user) -> str | None:
    avatar = getattr(user, "display_avatar", None)
    return getattr(avatar, "url", None) if avatar is not None else None


def _icon_url(guild) -> str | None:
    icon = getattr(guild, "icon", None)
    return getattr(icon, "url", None) if icon is not None else None


def build_member_record(
    member,
) -> tuple[int, str, str, str | None, bool, list[int], datetime.datetime | None]:
    """Serialize a Discord guild member into the tuple expected by MetadataRepository."""
    return (
        int(member.id),
        str(member.name),
        str(member.display_name),
        _avatar_url(member),
        bool(getattr(member, "bot", False)),
        [int(r.id) for r in getattr(member, "roles", ())],
        getattr(member, "joined_at", None),
    )


def build_channel_record(
    ch,
) -> tuple[int, str, str, int | None, int | None, str | None, int]:
    """Serialize a Discord guild channel or thread into the tuple expected by MetadataRepository."""
    parent = getattr(ch, "parent", None)
    cat = getattr(ch, "category", None) or (getattr(parent, "category", None) if parent is not None else None)
    parent_id_raw = getattr(ch, "parent_id", None)
    parent_id = int(parent_id_raw) if parent_id_raw is not None else (int(parent.id) if parent is not None else None)
    cat_id = int(cat.id) if cat is not None else None
    cat_name = str(cat.name) if cat is not None else None
    pos = int(getattr(ch, "position", 0) or 0)
    return (
        int(ch.id),
        str(ch.name),
        str(getattr(ch, "type", "text")),
        parent_id,
        cat_id,
        cat_name,
        pos,
    )


def build_role_record(role) -> tuple[int, str, int, int, bool]:
    """Serialize a Discord guild role into the tuple expected by MetadataRepository."""
    raw_color = getattr(role, "color", 0)
    color_val = int(raw_color.value) if hasattr(raw_color, "value") else int(raw_color or 0)
    return (
        int(role.id),
        str(role.name),
        color_val,
        int(getattr(role, "position", 0) or 0),
        bool(getattr(role, "managed", False)),
    )


class MetadataSyncService:
    """Keeps PostgreSQL Discord entity metadata tables in sync with live guild state."""

    def __init__(self, bot):
        self.bot = bot

    @property
    def db(self):
        return self.bot.db

    async def reconcile_guild_on_ready(self, guild) -> None:
        if not is_tracked_guild(getattr(guild, "id", None)):
            return

        member_records = [build_member_record(m) for m in getattr(guild, "members", ())]

        seen_cids: set[int] = set()
        channel_records: list[tuple[int, str, str, int | None, int | None, str | None, int]] = []
        for ch in [*getattr(guild, "channels", ()), *getattr(guild, "threads", ())]:
            cid = int(ch.id)
            if cid in seen_cids:
                continue
            seen_cids.add(cid)
            channel_records.append(build_channel_record(ch))

        role_records = [build_role_record(r) for r in getattr(guild, "roles", ())]

        await self.db.metadata.sync_guild_snapshot(
            guild.id,
            str(guild.name),
            _icon_url(guild),
            int(getattr(guild, "member_count", len(member_records)) or 0),
            member_records,
            channel_records,
            role_records,
        )
        log.info(
            f"Metadata startup sync for {guild.name} ({guild.id}): "
            f"members={len(member_records)}, channels={len(channel_records)}, roles={len(role_records)}."
        )

    async def handle_member_join(self, member) -> None:
        guild = getattr(member, "guild", None)
        if guild is None or not is_tracked_guild(guild.id):
            return
        uid, uname, dname, avatar, is_bot, role_ids, joined_at = build_member_record(member)
        await self.db.metadata.upsert_member(uid, guild.id, uname, dname, avatar, is_bot, role_ids, joined_at)

    async def handle_member_remove(self, member) -> None:
        guild = getattr(member, "guild", None)
        if guild is None or not is_tracked_guild(guild.id):
            return
        await self.db.metadata.mark_member_left(int(member.id), guild.id)

    async def handle_member_update(self, before, after) -> None:
        guild = getattr(after, "guild", None)
        if guild is None or not is_tracked_guild(guild.id):
            return
        after_rec = build_member_record(after)
        if build_member_record(before) == after_rec:
            return
        uid, uname, dname, avatar, is_bot, role_ids, joined_at = after_rec
        await self.db.metadata.upsert_member(uid, guild.id, uname, dname, avatar, is_bot, role_ids, joined_at)

    async def handle_user_update(self, before, after) -> None:
        if getattr(before, "name", None) == getattr(after, "name", None) and _avatar_url(before) == _avatar_url(after):
            return
        for guild in self.bot.guilds:
            if not is_tracked_guild(guild.id):
                continue
            member = guild.get_member(after.id)
            if member is not None:
                uid, uname, dname, avatar, is_bot, role_ids, joined_at = build_member_record(member)
                await self.db.metadata.upsert_member(uid, guild.id, uname, dname, avatar, is_bot, role_ids, joined_at)

    async def handle_channel_upsert(self, channel) -> None:
        guild = getattr(channel, "guild", None)
        if guild is None or not is_tracked_guild(guild.id):
            return
        cid, name, ctype, parent_id, cat_id, cat_name, pos = build_channel_record(channel)
        await self.db.metadata.upsert_channel(cid, guild.id, name, ctype, parent_id, cat_id, cat_name, pos)

    async def handle_channel_delete(self, channel) -> None:
        guild = getattr(channel, "guild", None)
        if guild is None or not is_tracked_guild(guild.id):
            return
        await self.db.metadata.mark_channel_deleted(int(channel.id), guild.id)

    async def handle_channel_update(self, before, after) -> None:
        guild = getattr(after, "guild", None)
        if guild is None or not is_tracked_guild(guild.id):
            return
        after_rec = build_channel_record(after)
        if build_channel_record(before) == after_rec:
            return
        cid, name, ctype, parent_id, cat_id, cat_name, pos = after_rec
        await self.db.metadata.upsert_channel(cid, guild.id, name, ctype, parent_id, cat_id, cat_name, pos)

    async def handle_role_upsert(self, role) -> None:
        guild = getattr(role, "guild", None)
        if guild is None or not is_tracked_guild(guild.id):
            return
        rid, name, color, pos, is_managed = build_role_record(role)
        await self.db.metadata.upsert_role(rid, guild.id, name, color, pos, is_managed)

    async def handle_role_delete(self, role) -> None:
        guild = getattr(role, "guild", None)
        if guild is None or not is_tracked_guild(guild.id):
            return
        await self.db.metadata.mark_role_deleted(int(role.id), guild.id)

    async def handle_role_update(self, before, after) -> None:
        guild = getattr(after, "guild", None)
        if guild is None or not is_tracked_guild(guild.id):
            return
        after_rec = build_role_record(after)
        if build_role_record(before) == after_rec:
            return
        rid, name, color, pos, is_managed = after_rec
        await self.db.metadata.upsert_role(rid, guild.id, name, color, pos, is_managed)

    async def handle_guild_update(self, before, after) -> None:
        if not is_tracked_guild(getattr(after, "id", None)):
            return
        if (
            before.name == after.name
            and _icon_url(before) == _icon_url(after)
            and getattr(before, "member_count", None) == getattr(after, "member_count", None)
        ):
            return
        await self.db.metadata.upsert_guild(
            after.id,
            str(after.name),
            _icon_url(after),
            int(getattr(after, "member_count", 0) or 0),
        )

