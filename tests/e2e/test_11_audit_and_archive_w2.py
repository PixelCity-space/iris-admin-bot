"""E2E Scenarios 76-82: Extended Audit Events, Anti-Recursion, and Archive Forbidden Sync."""

import datetime
from types import SimpleNamespace

import discord

from iris.discord.cogs.archive import ArchiveCog
from iris.discord.cogs.logging import LoggingCog
from tests.e2e.harness import FakeInteraction


class FakeEmoji:
    def __init__(self, emoji_id: int, name: str):
        self.id = emoji_id
        self.name = name

    def __eq__(self, other):
        return isinstance(other, FakeEmoji) and self.id == other.id

    def __str__(self):
        return f"<:{self.name}:{self.id}>"


async def test_scenario_76_member_nick_update_logs_while_status_noop_does_not(e2e_env):
    bot, guild, db, refs = e2e_env
    alice = guild.add_member(111, "alice")
    cog = LoggingCog(bot)

    before_nick = SimpleNamespace(id=alice.id, name="alice", bot=False, nick="OldNick", roles=alice.roles, display_avatar=alice.display_avatar, mention=alice.mention)
    after_nick = SimpleNamespace(id=alice.id, name="alice", bot=False, nick="NewNick", roles=alice.roles, display_avatar=alice.display_avatar, mention=alice.mention)
    await cog.on_member_update(before_nick, after_nick)
    assert len(refs["logs"].messages) == 1
    assert any("OldNick" in f.value and "NewNick" in f.value for f in refs["logs"].messages[0].embeds[0].fields)

    # Same nick & roles -> should emit nothing.
    await cog.on_member_update(after_nick, after_nick)
    assert len(refs["logs"].messages) == 1


async def test_scenario_77_ban_and_unban_attach_moderator_and_ignore_bots(e2e_env):
    bot, guild, db, refs = e2e_env
    bob = guild.add_member(222, "bob")
    mod_x = guild.add_member(777, "mod_x")
    other_bot = guild.add_member(888, "other_bot", bot=True)

    now = datetime.datetime.now(datetime.timezone.utc)
    guild.audit_entries.extend([
        SimpleNamespace(action=discord.AuditLogAction.ban, target=SimpleNamespace(id=bob.id), user=mod_x, created_at=now),
        SimpleNamespace(action=discord.AuditLogAction.unban, target=SimpleNamespace(id=bob.id), user=mod_x, created_at=now),
    ])

    cog = LoggingCog(bot)
    await cog.on_member_ban(guild, bob)
    await cog.on_member_unban(guild, bob)
    await cog.on_member_ban(guild, other_bot)  # Ignored when log_bots=false

    assert len(refs["logs"].messages) == 2
    for msg in refs["logs"].messages:
        assert any(mod_x.mention in f.value for f in msg.embeds[0].fields)


async def test_scenario_78_role_create_and_channel_update_delete_log_actor(e2e_env):
    bot, guild, db, refs = e2e_env
    mod_x = guild.add_member(777, "mod_x")
    new_role = guild.add_role(5055, "RaidLeader", position=2)
    temp_chan = guild.add_channel(1055, "temp-voice")

    now = datetime.datetime.now(datetime.timezone.utc)
    guild.audit_entries.extend([
        SimpleNamespace(action=discord.AuditLogAction.role_create, target=SimpleNamespace(id=new_role.id), user=mod_x, created_at=now),
        SimpleNamespace(action=discord.AuditLogAction.channel_update, target=SimpleNamespace(id=refs["general"].id), user=mod_x, created_at=now),
        SimpleNamespace(action=discord.AuditLogAction.channel_delete, target=SimpleNamespace(id=temp_chan.id), user=mod_x, created_at=now),
    ])

    cog = LoggingCog(bot)
    await cog.on_guild_role_create(new_role)
    before_ch = SimpleNamespace(id=refs["general"].id, guild=guild, name="general", category=None, mention=refs["general"].mention)
    after_ch = SimpleNamespace(id=refs["general"].id, guild=guild, name="chat", category=None, mention=refs["general"].mention)
    await cog.on_guild_channel_update(before_ch, after_ch)
    await cog.on_guild_channel_delete(temp_chan)

    assert len(refs["logs"].messages) == 3
    assert any("general" in f.value and "chat" in f.value for f in refs["logs"].messages[1].embeds[0].fields)


async def test_scenario_79_bulk_emoji_update_logs_create_rename_and_delete(e2e_env):
    bot, guild, db, refs = e2e_env
    e_old = FakeEmoji(1, "old_name")
    e_renamed = FakeEmoji(1, "new_name")
    e_del = FakeEmoji(2, "removed_emoji")
    e_new = FakeEmoji(3, "fresh_emoji")

    cog = LoggingCog(bot)
    await cog.on_guild_emojis_update(guild, [e_old, e_del], [e_renamed, e_new])

    assert len(refs["logs"].messages) == 3
    all_desc = " ".join(m.embeds[0].description for m in refs["logs"].messages)
    assert "fresh_emoji" in all_desc and "removed_emoji" in all_desc


async def test_scenario_80_slash_command_completion_logs_name_and_options(e2e_env):
    bot, guild, db, refs = e2e_env
    alice = guild.add_member(111, "alice")
    cog = LoggingCog(bot)

    inter = FakeInteraction(guild, alice, channel=refs["general"], data={"options": [{"name": "timeframe", "value": "weekly"}]})
    cmd = SimpleNamespace(qualified_name="top")
    await cog.on_app_command_completion(inter, cmd)

    assert len(refs["logs"].messages) == 1
    embed = refs["logs"].messages[0].embeds[0]
    assert "top" in embed.description
    assert any("weekly" in f.value for f in embed.fields)


async def test_scenario_81_log_channel_delete_and_edit_do_not_recurse(e2e_env):
    bot, guild, db, refs = e2e_env
    alice = guild.add_member(111, "alice")
    cog = LoggingCog(bot)
    audit_msg = await refs["logs"].send("existing audit post")
    count_before = len(refs["logs"].messages)

    await cog.on_raw_message_delete(
        SimpleNamespace(guild_id=guild.id, channel_id=refs["logs"].id, message_id=audit_msg.id, cached_message=audit_msg)
    )
    await cog.on_raw_message_edit(
        SimpleNamespace(
            guild_id=guild.id,
            channel_id=refs["logs"].id,
            message_id=audit_msg.id,
            cached_message=audit_msg,
            data={"content": "tampered", "author": {"id": str(alice.id), "bot": False}},
        )
    )
    assert len(refs["logs"].messages) == count_before


async def test_scenario_82_historical_sync_marks_forbidden_channel_completed_permanently(e2e_env):
    bot, guild, db, refs = e2e_env
    # Make private-vault appear readable to permissions_for, but throw Forbidden inside channel.history!
    vault = guild.add_channel(1098, "private-vault")
    for ch in guild.text_channels:
        if ch.id != vault.id:
            await db.archive.update_sync_state(guild.id, ch.id, None, True)

    async def broken_history(limit=100, before=None):
        raise discord.Forbidden(SimpleNamespace(status=403, reason="Forbidden"), "No access")
        yield  # make it an async generator

    vault.history = broken_history

    archive_cog = ArchiveCog(bot)
    await archive_cog.historical_sync_loop.coro(archive_cog)

    state = await db.archive.get_sync_state(guild.id, vault.id)
    assert state["is_completed"] is True
    assert (guild.id, vault.id) in archive_cog._completed_sync_channels
