"""E2E tests for Discord guild, member, channel/thread, and role metadata DB sync."""

import copy
from types import SimpleNamespace

import discord

from iris.discord.cogs.events import EventsCog
from tests.e2e.fakes import FakeAsset, FakeGuild


async def test_metadata_sync_on_ready_persists_guild_members_channels_threads_and_roles(e2e_env):
    bot, guild, db, refs = e2e_env
    r_vip = guild.add_role(4100, "VIP", position=5, color=0xFF5500)
    alice = guild.add_member(111, "alice", display_name="Alice ✨", roles=[guild.default_role, r_vip])
    bob = guild.add_member(222, "bob", display_name="Bob")

    cat = guild.add_channel(1050, "Community", channel_type=discord.ChannelType.category, position=1)
    forum = guild.add_channel(1051, "forum-help", channel_type=discord.ChannelType.forum, category=cat, position=2)
    thread = SimpleNamespace(
        id=90001,
        name="Help thread #1",
        type=discord.ChannelType.public_thread,
        guild=guild,
        parent=forum,
        parent_id=forum.id,
        category=cat,
        position=0,
    )
    guild.threads = [thread]

    events_cog = EventsCog(bot)
    await events_cog.on_ready()

    g_meta = await db.metadata.get_guild_metadata(guild.id)
    assert g_meta is not None
    assert g_meta["name"] == guild.name
    assert g_meta["icon_url"] == guild.icon.url
    assert g_meta["member_count"] == guild.member_count

    members = await db.metadata.get_guild_members(guild.id)
    assert alice.id in members and bob.id in members
    assert members[alice.id]["display_name"] == "Alice ✨"
    assert members[alice.id]["in_guild"] is True
    assert r_vip.id in members[alice.id]["role_ids"]
    assert members[9999]["is_bot"] is True

    channels = await db.metadata.get_guild_channels(guild.id)
    assert refs["general"].id in channels
    assert forum.id in channels
    assert channels[forum.id]["category_id"] == cat.id
    assert channels[forum.id]["category_name"] == "Community"
    assert thread.id in channels
    assert channels[thread.id]["parent_id"] == forum.id
    assert channels[thread.id]["category_id"] == cat.id
    assert channels[thread.id]["is_deleted"] is False

    roles = await db.metadata.get_guild_roles(guild.id)
    assert r_vip.id in roles
    assert roles[r_vip.id]["name"] == "VIP"
    assert roles[r_vip.id]["color"] == 0xFF5500
    assert roles[r_vip.id]["is_deleted"] is False


async def test_metadata_sync_marks_departed_members_and_deleted_entities_on_reconcile(e2e_env):
    bot, guild, db, _refs = e2e_env
    alice = guild.add_member(111, "alice", display_name="Alice")
    bob = guild.add_member(222, "bob", display_name="Bob")
    r_temp = guild.add_role(4101, "TempRole", position=2)
    ch_temp = guild.add_channel(1060, "temp-room")

    events_cog = EventsCog(bot)
    await events_cog.on_ready()

    guild.members.remove(bob)
    guild.roles.remove(r_temp)
    guild.channels.remove(ch_temp)

    await events_cog.on_ready()

    all_members = await db.metadata.get_guild_members(guild.id, include_departed=True)
    assert all_members[alice.id]["in_guild"] is True
    assert all_members[bob.id]["in_guild"] is False
    assert all_members[bob.id]["display_name"] == "Bob"

    present_members = await db.metadata.get_guild_members(guild.id, include_departed=False)
    assert bob.id not in present_members and alice.id in present_members

    all_channels = await db.metadata.get_guild_channels(guild.id, include_deleted=True)
    assert all_channels[ch_temp.id]["is_deleted"] is True
    assert all_channels[ch_temp.id]["name"] == "temp-room"
    assert ch_temp.id not in await db.metadata.get_guild_channels(guild.id, include_deleted=False)

    all_roles = await db.metadata.get_guild_roles(guild.id, include_deleted=True)
    assert all_roles[r_temp.id]["is_deleted"] is True
    assert r_temp.id not in await db.metadata.get_guild_roles(guild.id, include_deleted=False)


async def test_metadata_sync_live_events_and_noop_diff_filtering(e2e_env, monkeypatch):
    bot, guild, db, refs = e2e_env
    alice = guild.add_member(111, "alice", display_name="Alice")
    r_vip = guild.add_role(4102, "VIP", position=3, color=0x112233)

    events_cog = EventsCog(bot)
    await events_cog.on_ready()

    # Spy on upsert_member to verify no-op member_update skips DB writes.
    upsert_calls = {"count": 0}
    orig_upsert_member = db.metadata.upsert_member

    async def spy_upsert_member(*args, **kwargs):
        upsert_calls["count"] += 1
        return await orig_upsert_member(*args, **kwargs)

    monkeypatch.setattr(db.metadata, "upsert_member", spy_upsert_member)

    before_same = copy.copy(alice)
    await events_cog.on_member_update(before_same, alice)
    assert upsert_calls["count"] == 0

    # Real member update (display_name + roles + avatar) triggers DB write.
    before_diff = copy.copy(alice)
    before_diff.roles = list(alice.roles)
    alice.display_name = "Alice Renamed"
    alice.roles.append(r_vip)
    alice.display_avatar = FakeAsset("https://cdn.example.com/avatar/111_new.png")
    await events_cog.on_member_update(before_diff, alice)
    assert upsert_calls["count"] == 1

    m_row = (await db.metadata.get_guild_members(guild.id, user_ids=[alice.id]))[alice.id]
    assert m_row["display_name"] == "Alice Renamed"
    assert m_row["avatar_url"] == "https://cdn.example.com/avatar/111_new.png"
    assert r_vip.id in m_row["role_ids"]

    # on_user_update syncs global username/avatar changes.
    u_before = SimpleNamespace(id=alice.id, name="alice", display_avatar=FakeAsset("https://cdn.example.com/avatar/111_new.png"))
    alice.name = "alice_new"
    await events_cog.on_user_update(u_before, alice)
    assert upsert_calls["count"] == 2
    assert (await db.metadata.get_guild_members(guild.id, user_ids=[alice.id]))[alice.id]["username"] == "alice_new"

    # Thread create / update / delete.
    thread = SimpleNamespace(
        id=90002,
        name="Thread A",
        type=discord.ChannelType.public_thread,
        guild=guild,
        parent=refs["general"],
        parent_id=refs["general"].id,
        category=None,
        position=0,
    )
    await events_cog.on_thread_create(thread)
    ch_row = (await db.metadata.get_guild_channels(guild.id))[thread.id]
    assert ch_row["name"] == "Thread A" and ch_row["parent_id"] == refs["general"].id

    thread_before = copy.copy(thread)
    thread.name = "Thread B"
    await events_cog.on_thread_update(thread_before, thread)
    assert (await db.metadata.get_guild_channels(guild.id))[thread.id]["name"] == "Thread B"

    await events_cog.on_thread_delete(thread)
    assert (await db.metadata.get_guild_channels(guild.id))[thread.id]["is_deleted"] is True

    # Role create / update / delete + Guild update.
    r_new = guild.add_role(4200, "Gamer", position=4, color=0x00FF00)
    await events_cog.on_guild_role_create(r_new)
    r_before = copy.copy(r_new)
    r_new.name = "ProGamer"
    r_new.color = discord.Color(0x0000FF)
    await events_cog.on_guild_role_update(r_before, r_new)
    r_row = (await db.metadata.get_guild_roles(guild.id))[r_new.id]
    assert r_row["name"] == "ProGamer" and r_row["color"] == 0x0000FF
    await events_cog.on_guild_role_delete(r_new)
    assert (await db.metadata.get_guild_roles(guild.id))[r_new.id]["is_deleted"] is True

    g_before = copy.copy(guild)
    guild.name = "Iris Renamed Guild"
    await events_cog.on_guild_update(g_before, guild)
    assert (await db.metadata.get_guild_metadata(guild.id))["name"] == "Iris Renamed Guild"


async def test_metadata_sync_ignores_untracked_secondary_guild(e2e_env):
    bot, _guild, db, _refs = e2e_env
    secondary = FakeGuild(guild_id=999, name="Untracked Server", owner_id=77)
    stranger = secondary.add_member(555, "stranger")
    bot.guilds.append(secondary)

    events_cog = EventsCog(bot)
    await events_cog.on_ready()
    await events_cog.on_member_join(stranger)

    assert await db.metadata.get_guild_metadata(secondary.id) is None
    assert await db.metadata.get_guild_members(secondary.id) == {}

