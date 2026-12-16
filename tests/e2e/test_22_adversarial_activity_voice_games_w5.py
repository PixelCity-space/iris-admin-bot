"""Wave 5 Adversarial E2E Scenarios (01 - 19): Activity, Buffering, Voice, Inactivity & Games."""

import datetime
from types import SimpleNamespace

import discord

from iris.config import Config
from iris.discord.cogs.events import EventsCog
from iris.discord.cogs.logging import LoggingCog
from iris.services.game_tracker import GameTracker
from iris.services.voice_tracker import VoiceTracker
from tests.e2e.fakes import FakeMessage, move_member_voice


def _act(atype: discord.ActivityType, name: str):
    return SimpleNamespace(type=atype, name=name)


def _spotify(title: str):
    return SimpleNamespace(type=discord.ActivityType.listening, name="Spotify", title=title)


# ---------------------------------------------------------------------------
# Feature: Message Scoring, Media & Anti-Spam Boundaries (01 - 06)
# ---------------------------------------------------------------------------


async def test_w5_01_delete_message_before_buffer_flush_persists_cleanly(e2e_env):
    bot, guild, db, refs = e2e_env
    alice = guild.add_member(111, "alice")
    events_cog = EventsCog(bot)
    log_cog = LoggingCog(bot)
    await events_cog.cog_load()
    try:
        msg = FakeMessage(91001, refs["general"], alice, content="quick post")
        refs["general"].messages.append(msg)
        await events_cog.on_message(msg)
        assert bot.activity_tracker.buffer.has_pending

        await msg.delete()
        await log_cog.on_raw_message_delete(
            SimpleNamespace(guild_id=guild.id, channel_id=refs["general"].id, message_id=msg.id, cached_message=msg)
        )
        await bot.activity_tracker.buffer.flush()

        row = await db.activity.get_user_data(alice.id, guild.id)
        assert row is not None and row["message_count"] == 1
        assert len(refs["logs"].messages) == 1
    finally:
        await events_cog.cog_unload()


async def test_w5_02_punctuation_wrapped_repeated_words_do_not_inflate_score(e2e_env):
    bot, guild, db, refs = e2e_env
    alice = guild.add_member(111, "alice")
    bob = guild.add_member(222, "bob")
    cog = EventsCog(bot)

    await cog.on_message(FakeMessage(91002, refs["general"], alice, content="spam! spam? spam, spam."))
    await cog.on_message(FakeMessage(91003, refs["general"], bob, content="spam!"))

    r_alice = await db.activity.get_user_data(alice.id, guild.id)
    r_bob = await db.activity.get_user_data(bob.id, guild.id)
    assert r_alice is not None and r_bob is not None
    # Punctuation variants of the same repeated word must not earn extra length bonus over a single word.
    assert r_alice["points_total"] == r_bob["points_total"]


async def test_w5_03_spoiler_wrapped_media_url_still_awards_media_bonus(e2e_env):
    bot, guild, db, refs = e2e_env
    alice = guild.add_member(111, "alice")
    cog = EventsCog(bot)

    await cog.on_message(FakeMessage(91004, refs["general"], alice, content="<https://youtu.be/dQw4w9WgXcQ>"))
    row = await db.activity.get_user_data(alice.id, guild.id)
    assert row is not None
    assert row["media_count"] == 1
    assert row["points_total"] >= Config.POINTS_MESSAGE_BASE + Config.POINTS_MEDIA_BONUS


async def test_w5_04_thread_under_excluded_parent_channel_is_excluded(e2e_env):
    bot, guild, db, refs = e2e_env
    alice = guild.add_member(111, "alice")
    thread = guild.add_channel(1099, "spam-thread", channel_type=discord.ChannelType.public_thread)
    thread.parent_id = refs["excluded"].id
    thread.parent = refs["excluded"]

    cog = EventsCog(bot)
    for i in range(5):
        await cog.on_message(FakeMessage(91010 + i, thread, alice, content=f"thread msg {i}"))

    assert await db.activity.get_user_data(alice.id, guild.id) is None


async def test_w5_05_removing_and_readding_same_reaction_does_not_double_award(e2e_env):
    bot, guild, db, refs = e2e_env
    alice = guild.add_member(111, "alice")
    bob = guild.add_member(222, "bob")
    post = FakeMessage(91020, refs["general"], alice, content="nice")
    refs["general"].messages.append(post)

    events_cog = EventsCog(bot)
    payload = SimpleNamespace(
        guild_id=guild.id,
        channel_id=refs["general"].id,
        user_id=bob.id,
        member=bob,
        message_id=post.id,
        emoji="🔥",
    )
    await events_cog.on_raw_reaction_add(payload)
    # Simulate cooldown expiry so only per-message dedup protects against farm-toggling.
    bot.activity_tracker._reaction_last_awarded.clear()
    await events_cog.on_raw_reaction_add(payload)

    row = await db.activity.get_user_data(bob.id, guild.id)
    assert row is not None
    assert row["reaction_count"] == 1
    assert row["points_total"] == Config.POINTS_REACTION


async def test_w5_06_activity_buffer_preserves_multichannel_increments_across_db_outage(e2e_env, monkeypatch):
    bot, guild, db, refs = e2e_env
    alice = guild.add_member(111, "alice")
    ch_memes = guild.add_channel(1050, "memes")
    cog = EventsCog(bot)
    await cog.cog_load()
    try:
        await cog.on_message(FakeMessage(91030, refs["general"], alice, content="first"))
        await cog.on_message(FakeMessage(91031, refs["general"], alice, content="second"))

        orig_flush = db.activity.flush_activity_batch

        async def boom(*_args, **_kwargs):
            raise RuntimeError("pg down")

        monkeypatch.setattr(db.activity, "flush_activity_batch", boom)
        await bot.activity_tracker.buffer.flush()
        assert bot.activity_tracker.buffer.has_pending

        await cog.on_message(FakeMessage(91032, ch_memes, alice, content="third during outage"))

        monkeypatch.setattr(db.activity, "flush_activity_batch", orig_flush)
        await bot.activity_tracker.buffer.flush()

        row = await db.activity.get_user_data(alice.id, guild.id)
        assert row is not None and row["message_count"] == 3
        async with db.pool.acquire() as conn:
            c_gen = await conn.fetchval(
                "SELECT SUM(messages) FROM daily_stats WHERE user_id = $1 AND channel_id = $2",
                alice.id,
                refs["general"].id,
            )
            c_mem = await conn.fetchval(
                "SELECT SUM(messages) FROM daily_stats WHERE user_id = $1 AND channel_id = $2",
                alice.id,
                ch_memes.id,
            )
        assert c_gen == 2 and c_mem == 1
    finally:
        await cog.cog_unload()


# ---------------------------------------------------------------------------
# Feature: Voice Sessions, Multi-Account Edge Cases & Basic Member (07 - 13)
# ---------------------------------------------------------------------------


async def test_w5_07_peer_deafen_vs_move_to_afk_splits_remaining_user_correctly(e2e_env, monkeypatch):
    bot, guild, db, refs = e2e_env
    alice = guild.add_member(111, "alice")
    bob = guild.add_member(222, "bob")

    t0 = datetime.datetime(2026, 12, 13, 12, 0, tzinfo=datetime.UTC)
    now_ref = {"t": t0}
    monkeypatch.setattr("iris.services.voice_tracker.utc_now", lambda: now_ref["t"])

    b1, a1 = move_member_voice(alice, refs["voice1"])
    await bot.voice_tracker.handle_voice_state_update(alice, b1, a1)
    b2, a2 = move_member_voice(bob, refs["voice1"])
    await bot.voice_tracker.handle_voice_state_update(bob, b2, a2)

    now_ref["t"] = t0 + datetime.timedelta(minutes=10)
    b3, a3 = move_member_voice(bob, refs["voice1"], self_deaf=True)
    await bot.voice_tracker.handle_voice_state_update(bob, b3, a3)
    assert (guild.id, bob.id) not in bot.voice_tracker.active_sessions
    assert bot.voice_tracker.active_sessions[(guild.id, alice.id)].multiplier == 0

    now_ref["t"] = t0 + datetime.timedelta(minutes=20)
    b4, a4 = move_member_voice(bob, refs["afk"])
    await bot.voice_tracker.handle_voice_state_update(bob, b4, a4)
    assert bot.voice_tracker.active_sessions[(guild.id, alice.id)].multiplier == 0

    now_ref["t"] = t0 + datetime.timedelta(minutes=30)
    b5, a5 = move_member_voice(alice, None)
    await bot.voice_tracker.handle_voice_state_update(alice, b5, a5)

    r_bob = await db.activity.get_user_data(bob.id, guild.id)
    r_alice = await db.activity.get_user_data(alice.id, guild.id)
    assert r_bob is not None and abs(r_bob["voice_minutes"] - 10.0) < 0.01
    assert r_alice is not None and abs(r_alice["voice_minutes"] - 30.0) < 0.01
    assert abs(r_alice["points_total"] - (10.0 * Config.POINTS_VOICE)) < 0.05


async def test_w5_08_alt_joining_second_channel_alone_preserves_mains_peer_multiplier(e2e_env, monkeypatch):
    bot, guild, db, refs = e2e_env
    alice = guild.add_member(111, "alice")
    alice_alt = guild.add_member(112, "alice_alt")
    bob = guild.add_member(222, "bob")
    monkeypatch.setattr(Config, "USER_MAPPING", {alice_alt.id: alice.id})

    t0 = datetime.datetime(2026, 12, 13, 13, 0, tzinfo=datetime.UTC)
    now_ref = {"t": t0}
    monkeypatch.setattr("iris.services.voice_tracker.utc_now", lambda: now_ref["t"])

    b1, a1 = move_member_voice(bob, refs["voice1"])
    await bot.voice_tracker.handle_voice_state_update(bob, b1, a1)
    b2, a2 = move_member_voice(alice, refs["voice1"])
    await bot.voice_tracker.handle_voice_state_update(alice, b2, a2)

    now_ref["t"] = t0 + datetime.timedelta(minutes=5)
    b3, a3 = move_member_voice(alice_alt, refs["voice2"])
    await bot.voice_tracker.handle_voice_state_update(alice_alt, b3, a3)
    assert bot.voice_tracker.active_sessions[(guild.id, alice.id)].multiplier == Config.POINTS_VOICE

    now_ref["t"] = t0 + datetime.timedelta(minutes=10)
    b4, a4 = move_member_voice(alice_alt, None)
    await bot.voice_tracker.handle_voice_state_update(alice_alt, b4, a4)
    b5, a5 = move_member_voice(alice, None)
    await bot.voice_tracker.handle_voice_state_update(alice, b5, a5)

    row = await db.activity.get_user_data(alice.id, guild.id)
    assert row is not None and abs(row["voice_minutes"] - 10.0) < 0.05


async def test_w5_09_stopping_stream_mid_call_splits_stream_from_voice_minutes(e2e_env, monkeypatch):
    bot, guild, db, refs = e2e_env
    alice = guild.add_member(111, "alice")
    bob = guild.add_member(222, "bob")
    alice.activities = [_act(discord.ActivityType.playing, "WoW")]

    t0 = datetime.datetime(2026, 12, 13, 14, 0, tzinfo=datetime.UTC)
    now_ref = {"t": t0}
    monkeypatch.setattr("iris.services.voice_tracker.utc_now", lambda: now_ref["t"])

    b1, a1 = move_member_voice(bob, refs["voice1"])
    await bot.voice_tracker.handle_voice_state_update(bob, b1, a1)
    b2, a2 = move_member_voice(alice, refs["voice1"], self_stream=True)
    await bot.voice_tracker.handle_voice_state_update(alice, b2, a2)

    now_ref["t"] = t0 + datetime.timedelta(minutes=15)
    b3, a3 = move_member_voice(alice, refs["voice1"], self_stream=False)
    await bot.voice_tracker.handle_voice_state_update(alice, b3, a3)

    now_ref["t"] = t0 + datetime.timedelta(minutes=25)
    b4, a4 = move_member_voice(alice, None)
    await bot.voice_tracker.handle_voice_state_update(alice, b4, a4)

    row = await db.activity.get_user_data(alice.id, guild.id)
    assert row is not None
    assert abs(row["stream_minutes"] - 15.0) < 0.05
    assert abs(row["voice_minutes"] - 25.0) < 0.05


async def test_w5_10_moving_to_afk_while_bot_offline_finalizes_stale_session_on_boot(e2e_env, monkeypatch):
    bot, guild, db, refs = e2e_env
    alice = guild.add_member(111, "alice")
    bob = guild.add_member(222, "bob")

    t0 = datetime.datetime(2026, 12, 13, 15, 0, tzinfo=datetime.UTC)
    monkeypatch.setattr("iris.services.voice_tracker.utc_now", lambda: t0)
    b1, a1 = move_member_voice(bob, refs["voice1"])
    await bot.voice_tracker.handle_voice_state_update(bob, b1, a1)
    b2, a2 = move_member_voice(alice, refs["voice1"])
    await bot.voice_tracker.handle_voice_state_update(alice, b2, a2)

    # Simulate restart while Alice moved into #AFK.
    move_member_voice(alice, refs["afk"])
    fresh_tracker = VoiceTracker(bot)
    db_sessions = await db.voice.get_active_voice_sessions()
    await fresh_tracker.reconcile_guild_on_ready(
        guild, [m for m in guild.members if not m.bot], db_sessions, t0 + datetime.timedelta(minutes=12)
    )

    assert (guild.id, alice.id) not in fresh_tracker.active_sessions
    row = await db.activity.get_user_data(alice.id, guild.id)
    assert row is not None and abs(row["voice_minutes"] - 12.0) < 0.05


async def test_w5_11_reaward_basic_member_after_mod_removal_when_threshold_met(e2e_env, monkeypatch):
    bot, guild, db, refs = e2e_env
    alice = guild.add_member(111, "alice")
    bob = guild.add_member(222, "bob")

    t0 = datetime.datetime(2026, 12, 13, 16, 0, tzinfo=datetime.UTC)
    now_ref = {"t": t0}
    monkeypatch.setattr("iris.services.voice_tracker.utc_now", lambda: now_ref["t"])

    move_member_voice(bob, refs["voice1"])
    b1, a1 = move_member_voice(alice, refs["voice1"])
    await bot.voice_tracker.handle_voice_state_update(alice, b1, a1)
    now_ref["t"] = t0 + datetime.timedelta(minutes=20)
    b2, a2 = move_member_voice(alice, None)
    await bot.voice_tracker.handle_voice_state_update(alice, b2, a2)
    assert refs["r_basic"] in alice.roles

    # Mod strips Basic Member manually.
    await alice.remove_roles(refs["r_basic"])
    assert refs["r_basic"] not in alice.roles

    b3, a3 = move_member_voice(alice, refs["voice1"])
    await bot.voice_tracker.handle_voice_state_update(alice, b3, a3)
    now_ref["t"] = t0 + datetime.timedelta(minutes=25)
    b4, a4 = move_member_voice(alice, None)
    await bot.voice_tracker.handle_voice_state_update(alice, b4, a4)
    assert refs["r_basic"] in alice.roles


async def test_w5_12_call_with_deafened_peer_records_zero_overlap(e2e_env, monkeypatch):
    bot, guild, db, refs = e2e_env
    alice = guild.add_member(111, "alice")
    bob = guild.add_member(222, "bob")

    t0 = datetime.datetime(2026, 12, 13, 17, 0, tzinfo=datetime.UTC)
    now_ref = {"t": t0}
    monkeypatch.setattr("iris.services.voice_tracker.utc_now", lambda: now_ref["t"])

    b1, a1 = move_member_voice(bob, refs["voice1"], self_deaf=True)
    await bot.voice_tracker.handle_voice_state_update(bob, b1, a1)
    b2, a2 = move_member_voice(alice, refs["voice1"])
    await bot.voice_tracker.handle_voice_state_update(alice, b2, a2)

    now_ref["t"] = t0 + datetime.timedelta(minutes=10)
    b3, a3 = move_member_voice(alice, None)
    await bot.voice_tracker.handle_voice_state_update(alice, b3, a3)

    bundle = await db.stats.get_user_profile_bundle(alice.id, guild.id)
    assert bundle is not None and bundle["partners"] == []


async def test_w5_13_stage1_voice_join_leave_and_rejoin_after_60s_clears_stage2(e2e_env, monkeypatch):
    bot, guild, db, refs = e2e_env
    alice = guild.add_member(111, "alice", roles=[guild.default_role, refs["r_s1"]])
    bob = guild.add_member(222, "bob")
    move_member_voice(bob, refs["voice1"])

    t0 = datetime.datetime(2026, 12, 13, 18, 0, tzinfo=datetime.UTC)
    now_ref = {"t": t0}
    monkeypatch.setattr("iris.services.voice_tracker.utc_now", lambda: now_ref["t"])
    monkeypatch.setattr("iris.services.inactivity.utc_now", lambda: now_ref["t"])

    b1, a1 = move_member_voice(alice, refs["voice1"])
    await bot.voice_tracker.handle_voice_state_update(alice, b1, a1)
    assert refs["r_s1"] not in alice.roles and refs["r_s2"] in alice.roles

    now_ref["t"] = t0 + datetime.timedelta(seconds=20)
    b2, a2 = move_member_voice(alice, None)
    await bot.voice_tracker.handle_voice_state_update(alice, b2, a2)
    assert refs["r_s2"] in alice.roles

    now_ref["t"] = t0 + datetime.timedelta(seconds=120)
    b3, a3 = move_member_voice(alice, refs["voice1"])
    await bot.voice_tracker.handle_voice_state_update(alice, b3, a3)
    assert refs["r_s2"] not in alice.roles
    assert await db.activity.get_returned_at(alice.id, guild.id) is None


# ---------------------------------------------------------------------------
# Feature: Game Presence, Spotify Tracking & Role Cleanup (14 - 19)
# ---------------------------------------------------------------------------


async def test_w5_14_spotify_track_changes_keep_single_continuous_session(e2e_env, monkeypatch):
    bot, guild, db, _refs = e2e_env
    alice = guild.add_member(111, "alice")

    t0 = datetime.datetime(2026, 12, 13, 19, 0, tzinfo=datetime.UTC)
    now_ref = {"t": t0}
    monkeypatch.setattr("iris.services.game_tracker.utc_now", lambda: now_ref["t"])

    s1 = SimpleNamespace(bot=False, guild=guild, id=alice.id, activities=[])
    s2 = SimpleNamespace(bot=False, guild=guild, id=alice.id, activities=[_spotify("Track A")])
    await bot.tracker.handle_presence_update(s1, s2)
    orig_start = bot.tracker.active_sessions[(alice.id, guild.id, "Spotify")]

    now_ref["t"] = t0 + datetime.timedelta(minutes=3)
    s3 = SimpleNamespace(bot=False, guild=guild, id=alice.id, activities=[_spotify("Track B")])
    await bot.tracker.handle_presence_update(s2, s3)
    assert bot.tracker.active_sessions[(alice.id, guild.id, "Spotify")] == orig_start

    now_ref["t"] = t0 + datetime.timedelta(minutes=10)
    s4 = SimpleNamespace(bot=False, guild=guild, id=alice.id, activities=[])
    await bot.tracker.handle_presence_update(s3, s4)

    row = await db.activity.get_user_data(alice.id, guild.id)
    assert row is not None and abs(row["spotify_minutes"] - 10.0) < 0.05


async def test_w5_15_game_closed_during_bot_downtime_clears_orphan_active_session(e2e_env, monkeypatch):
    bot, guild, db, _refs = e2e_env
    alice = guild.add_member(111, "alice")
    guild.add_role(6010, "WoW", position=2)

    t0 = datetime.datetime(2026, 12, 13, 19, 30, tzinfo=datetime.UTC)
    await db.games.start_game_session(alice.id, guild.id, "WoW", t0)
    assert (alice.id, guild.id, "WoW") in await db.games.get_active_game_sessions()

    # Bot restarts while Alice already closed WoW (activities=[]).
    fresh_tracker = GameTracker(db, bot)
    await fresh_tracker.load_franchises()
    alice.activities = []
    await fresh_tracker.sync_guild_games_on_ready(guild, [m for m in guild.members if not m.bot])

    assert (alice.id, guild.id, "WoW") not in await db.games.get_active_game_sessions()


async def test_w5_16_prefix_untracked_game_after_franchise_game_assigns_prefixed_role(e2e_env, monkeypatch):
    bot, guild, _db, _refs = e2e_env
    alice = guild.add_member(111, "alice")
    monkeypatch.setattr(Config, "GAME_ROLE_PREFIX", "Player: ")
    r_wow = guild.add_role(6020, "Player: WoW", position=2)
    r_bg3 = guild.add_role(6021, "Player: Baldur's Gate 3", position=2)

    s0 = SimpleNamespace(bot=False, guild=guild, id=alice.id, activities=[])
    alice.activities = [_act(discord.ActivityType.playing, "World of Warcraft")]
    await bot.tracker.handle_presence_update(s0, alice)
    assert r_wow in alice.roles

    s1 = SimpleNamespace(bot=False, guild=guild, id=alice.id, activities=list(alice.activities))
    alice.activities = [_act(discord.ActivityType.playing, "Baldur's Gate 3")]
    await bot.tracker.handle_presence_update(s1, alice)
    assert r_bg3 in alice.roles and r_wow in alice.roles


async def test_w5_17_playing_game_on_day_29_rescues_role_from_30_day_cleanup(e2e_env, monkeypatch):
    bot, guild, db, _refs = e2e_env
    alice = guild.add_member(111, "alice")
    r_wow = guild.add_role(6030, "WoW", position=2)
    await alice.add_roles(r_wow)

    now = datetime.datetime.now(datetime.UTC)
    await db.games.update_game_activity(alice.id, guild.id, "WoW", bot_assigned=True)
    async with db.pool.acquire() as conn:
        await conn.execute(
            "UPDATE game_activity SET last_played = $1 WHERE user_id = $2",
            (now - datetime.timedelta(days=29)).replace(tzinfo=None),
            alice.id,
        )

    # Alice plays WoW for 5 minutes -> refreshes last_played.
    t_play = now
    monkeypatch.setattr("iris.services.game_tracker.utc_now", lambda: t_play)
    s0 = SimpleNamespace(bot=False, guild=guild, id=alice.id, activities=[])
    alice.activities = [_act(discord.ActivityType.playing, "World of Warcraft")]
    await bot.tracker.handle_presence_update(s0, alice)
    t_play = now + datetime.timedelta(minutes=5)
    s1 = SimpleNamespace(bot=False, guild=guild, id=alice.id, activities=list(alice.activities))
    alice.activities = []
    await bot.tracker.handle_presence_update(s1, alice)

    await bot.tracker.cleanup_inactive_roles(bot)
    assert r_wow in alice.roles


async def test_w5_18_inactive_game_cleanup_skips_departed_member_without_blocking_others(e2e_env):
    bot, guild, db, _refs = e2e_env
    bob = guild.add_member(222, "bob")
    r_dota = guild.add_role(6040, "Dota2", position=2)
    await bob.add_roles(r_dota)

    old_ts = (datetime.datetime.now(datetime.UTC) - datetime.timedelta(days=40)).replace(tzinfo=None)
    await db.games.update_game_activity(999777, guild.id, "WoW", bot_assigned=True)
    await db.games.update_game_activity(bob.id, guild.id, "Dota2", bot_assigned=True)
    async with db.pool.acquire() as conn:
        await conn.execute("UPDATE game_activity SET last_played = $1", old_ts)

    await bot.tracker.cleanup_inactive_roles(bot)
    assert r_dota not in bob.roles


async def test_w5_19_failed_game_role_hierarchy_does_not_mark_bot_assigned_true(e2e_env):
    bot, guild, db, _refs = e2e_env
    alice = guild.add_member(111, "alice")
    guild.add_role(6050, "WoW", position=100)  # Above bot top role (50).

    s0 = SimpleNamespace(bot=False, guild=guild, id=alice.id, activities=[])
    alice.activities = [_act(discord.ActivityType.playing, "World of Warcraft")]
    await bot.tracker.handle_presence_update(s0, alice)

    async with db.pool.acquire() as conn:
        bot_assigned = await conn.fetchval(
            "SELECT bot_assigned FROM game_activity WHERE user_id = $1 AND guild_id = $2 AND role_name = 'WoW'",
            alice.id,
            guild.id,
        )
    assert not bot_assigned
