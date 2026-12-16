"""E2E Scenarios 76-82: Extended Audit Events, Anti-Recursion, and Archive Forbidden Sync."""

import datetime
from types import SimpleNamespace

import discord

from iris.config import Config
from iris.discord.cogs.archive import ArchiveCog
from iris.discord.cogs.events import EventsCog
from iris.discord.cogs.logging import LoggingCog
from iris.ui.logging import LogCardView, LogField
from tests.e2e.fakes import FakeInteraction, FakeMessage


def _log_card_texts(msg: FakeMessage) -> list[str]:
    assert msg.view is not None and not msg.embeds
    container = msg.view.children[0]
    assert isinstance(container, discord.ui.Container)
    texts: list[str] = []
    for item in container.children:
        if isinstance(item, discord.ui.TextDisplay):
            texts.append(item.content)
        elif isinstance(item, discord.ui.Section):
            for child in item.children:
                if isinstance(child, discord.ui.TextDisplay):
                    texts.append(child.content)
    return texts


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
    assert any("OldNick" in t and "NewNick" in t for t in _log_card_texts(refs["logs"].messages[0]))

    # Same nick & roles -> should emit nothing.
    await cog.on_member_update(after_nick, after_nick)
    assert len(refs["logs"].messages) == 1


async def test_scenario_77_ban_and_unban_attach_moderator_and_ignore_bots(e2e_env):
    bot, guild, db, refs = e2e_env
    bob = guild.add_member(222, "bob")
    mod_x = guild.add_member(777, "mod_x")
    other_bot = guild.add_member(888, "other_bot", bot=True)

    now = datetime.datetime.now(datetime.UTC)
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
        assert any(mod_x.mention in t for t in _log_card_texts(msg))


async def test_scenario_78_role_create_and_channel_update_delete_log_actor(e2e_env):
    bot, guild, db, refs = e2e_env
    mod_x = guild.add_member(777, "mod_x")
    new_role = guild.add_role(5055, "RaidLeader", position=2)
    temp_chan = guild.add_channel(1055, "temp-voice")

    now = datetime.datetime.now(datetime.UTC)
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
    assert any("general" in t and "chat" in t for t in _log_card_texts(refs["logs"].messages[1]))


async def test_scenario_79_bulk_emoji_update_logs_create_rename_and_delete(e2e_env):
    bot, guild, db, refs = e2e_env
    e_old = FakeEmoji(1, "old_name")
    e_renamed = FakeEmoji(1, "new_name")
    e_del = FakeEmoji(2, "removed_emoji")
    e_new = FakeEmoji(3, "fresh_emoji")

    cog = LoggingCog(bot)
    await cog.on_guild_emojis_update(guild, [e_old, e_del], [e_renamed, e_new])

    assert len(refs["logs"].messages) == 3
    all_desc = " ".join(" ".join(_log_card_texts(m)) for m in refs["logs"].messages)
    assert "fresh_emoji" in all_desc and "removed_emoji" in all_desc


async def test_scenario_80_slash_command_completion_logs_name_and_options(e2e_env):
    bot, guild, db, refs = e2e_env
    alice = guild.add_member(111, "alice")
    cog = LoggingCog(bot)

    inter = FakeInteraction(guild, alice, channel=refs["general"], data={"options": [{"name": "timeframe", "value": "weekly"}]})
    cmd = SimpleNamespace(qualified_name="top")
    await cog.on_app_command_completion(inter, cmd)

    assert len(refs["logs"].messages) == 1
    texts = _log_card_texts(refs["logs"].messages[0])
    assert "top" in texts[0]
    assert any("weekly" in t for t in texts)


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

    states = await db.archive.get_sync_states_for_guild(guild.id)
    assert states[vault.id]["is_completed"] is True
    assert (guild.id, vault.id) in archive_cog.historical_sync.completed_channels


async def test_scenario_98_bulk_emoji_audit_logs_single_request_and_reaction_skips_fetch(e2e_env, monkeypatch):
    bot, guild, db, refs = e2e_env
    mod_x = guild.add_member(777, "mod_x")
    alice = guild.add_member(111, "alice")
    bob = guild.add_member(222, "bob")

    now = datetime.datetime.now(datetime.UTC)
    new_emojis = [FakeEmoji(900 + i, f"e_{i}") for i in range(6)]
    for e in new_emojis:
        guild.audit_entries.append(
            SimpleNamespace(action=discord.AuditLogAction.emoji_create, target=SimpleNamespace(id=e.id), user=mod_x, created_at=now)
        )

    audit_calls = {"count": 0}
    orig_audit_logs = guild.audit_logs

    def spy_audit_logs(*args, **kwargs):
        audit_calls["count"] += 1
        return orig_audit_logs(*args, **kwargs)

    monkeypatch.setattr(guild, "audit_logs", spy_audit_logs)
    log_cog = LoggingCog(bot)
    await log_cog.on_guild_emojis_update(guild, [], new_emojis)

    assert audit_calls["count"] == 1
    assert len(refs["logs"].messages) == 6
    assert all(f"@{mod_x.name}" in _log_card_texts(m)[0] for m in refs["logs"].messages)

    # Archived message author resolves from PostgreSQL without hitting Discord fetch_message REST API.
    await db.archive.insert_message(9501, guild.id, refs["general"].id, bob.id, bob.name, False, "old post", "", now)

    async def forbidden_fetch(_msg_id):
        raise AssertionError("fetch_message should not be called when message exists in archive/cache")

    monkeypatch.setattr(refs["general"], "fetch_message", forbidden_fetch)
    events_cog = EventsCog(bot)
    await events_cog.on_raw_reaction_add(
        SimpleNamespace(
            guild_id=guild.id,
            channel_id=refs["general"].id,
            user_id=alice.id,
            member=alice,
            message_id=9501,
            emoji="🔥",
        )
    )
    social = (await db.stats.get_user_profile_bundle(alice.id, guild.id))["social"]
    assert social["top_emoji"] == "🔥"
    assert social["top_target"] == bob.id


async def test_scenario_99_get_user_rank_preserves_ties_and_excludes_alts(e2e_env, monkeypatch):
    bot, guild, db, refs = e2e_env
    alice = guild.add_member(111, "alice")
    bob = guild.add_member(222, "bob")
    charlie = guild.add_member(333, "charlie")
    alt_charlie = guild.add_member(444, "alt_charlie")
    monkeypatch.setattr(Config, "USER_MAPPING", {alt_charlie.id: charlie.id})

    await db.activity.record_message_activity(alice.id, guild.id, refs["general"].id, points=100.0)
    await db.activity.record_message_activity(bob.id, guild.id, refs["general"].id, points=100.0)
    await db.activity.record_message_activity(charlie.id, guild.id, refs["general"].id, points=50.0)
    async with db.pool.acquire() as conn:
        await conn.execute(
            "INSERT INTO user_activity (user_id, guild_id, points_total) VALUES ($1, $2, 999.0)",
            alt_charlie.id, guild.id,
        )

    excluded = [alt_charlie.id]
    assert await db.stats.get_user_rank(alice.id, guild.id, None, excluded) == 1
    assert await db.stats.get_user_rank(bob.id, guild.id, None, excluded) == 1
    assert await db.stats.get_user_rank(charlie.id, guild.id, None, excluded) == 3
    assert await db.stats.get_user_rank(999999, guild.id, None, excluded) is None
    assert await db.stats.get_user_rank(charlie.id, guild.id, 7, excluded) == 3


async def test_scenario_100_stage2_returned_at_cache_skips_repeat_db_reads(e2e_env, monkeypatch):
    bot, guild, db, refs = e2e_env
    charlie = guild.add_member(112, "charlie", roles=[guild.default_role, refs["r_s1"]])

    calls = {"count": 0}
    orig_get_user_data = db.activity.get_user_data

    async def spy_get_user_data(*args, **kwargs):
        calls["count"] += 1
        return await orig_get_user_data(*args, **kwargs)

    monkeypatch.setattr(db.activity, "get_user_data", spy_get_user_data)

    cog = EventsCog(bot)
    await cog.on_message(FakeMessage(9601, refs["general"], charlie, content="back online now"))
    await cog.on_message(FakeMessage(9602, refs["general"], charlie, content="second message within 60s"))
    await cog.on_message(FakeMessage(9603, refs["general"], charlie, content="third message within 60s"))

    assert refs["r_s2"] in charlie.roles
    assert calls["count"] == 0


async def test_log_card_v2_layout_mentions_and_budget(e2e_env):
    bot, guild, _db, refs = e2e_env
    alice = guild.add_member(111, "alice")
    cog = LoggingCog(bot)

    # 1. Long edit diff (>1024 chars) is preserved beyond old embed 1024-char limit, mentions suppressed.
    long_before = "A" * 1400
    long_after = "B" * 1400
    before_msg = FakeMessage(9701, refs["general"], alice, content=long_before)
    edit_payload = SimpleNamespace(
        guild_id=guild.id,
        channel_id=refs["general"].id,
        message_id=9701,
        cached_message=before_msg,
        data={"content": long_after},
    )
    await cog.on_raw_message_edit(edit_payload)
    assert len(refs["logs"].messages) == 1
    sent = refs["logs"].messages[0]
    assert sent.allowed_mentions is not None and sent.allowed_mentions.users is False
    container = sent.view.children[0]
    assert isinstance(container, discord.ui.Container)
    assert isinstance(container.children[0], discord.ui.Section)
    assert isinstance(container.children[0].accessory, discord.ui.Thumbnail)
    texts = _log_card_texts(sent)
    assert long_before in texts[1] and long_after in texts[2]
    assert sent.components and sent.components[0]["type"] == 17

    # 2. Extreme payload (>5000 chars) is cleanly budgeted below Discord's 4000-char v2 limit.
    huge_view = LogCardView(
        title="**Message edited**",
        color=Config.COLOR_WARNING,
        actor_name="@alice",
        fields=[
            LogField("Before", "X" * 3000),
            LogField("After", "Y" * 3000),
        ],
    )
    huge_container = huge_view.children[0]
    assert isinstance(huge_container, discord.ui.Container)
    assert isinstance(huge_container.children[0], discord.ui.TextDisplay)
    total_chars = sum(len(item.content) for item in huge_container.children if isinstance(item, discord.ui.TextDisplay))
    assert total_chars <= 3900
    assert huge_view.to_components()[0]["type"] == 17
