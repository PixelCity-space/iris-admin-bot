"""E2E Wave 3 Scenarios 101-114: Anti-Spam Media/Threads, Dynamic Voice Peers, Batch Game Sync & Lifecycle."""

import datetime
from types import SimpleNamespace

import discord

from iris.config import Config
from iris.discord.cogs.events import EventsCog
from iris.services.activity import ActivityProcessor
from tests.e2e.fakes import FakeMessage, move_member_voice


def _playing(name: str):
    return SimpleNamespace(type=discord.ActivityType.playing, name=name)


def _listening_spotify():
    return SimpleNamespace(type=discord.ActivityType.listening, name="Spotify")


async def test_scenario_101_consecutive_empty_text_media_posts_bypass_duplicate_filter(e2e_env, monkeypatch):
    bot, guild, db, refs = e2e_env
    alice = guild.add_member(111, "alice")
    now = datetime.datetime(2026, 12, 13, 12, 0, tzinfo=datetime.timezone.utc)
    monkeypatch.setattr("iris.services.activity.utc_now", lambda: now)

    cog = EventsCog(bot)
    att1 = [SimpleNamespace(url="https://cdn.example.com/pic1.png")]
    att2 = [SimpleNamespace(url="https://cdn.example.com/pic2.png")]
    await cog.on_message(FakeMessage(10001, refs["general"], alice, content="", attachments=att1))
    await cog.on_message(FakeMessage(10002, refs["general"], alice, content="", attachments=att2))

    row = await db.activity.get_user_data(alice.id, guild.id)
    expected = 2 * (Config.POINTS_MESSAGE_BASE + Config.POINTS_MEDIA_BONUS)
    assert row["message_count"] == 2
    assert row["media_count"] == 2
    assert abs(row["points_total"] - expected) < 1e-4


async def test_scenario_102_dm_ignored_and_guild_thread_scored_cleanly(e2e_env):
    bot, guild, db, refs = e2e_env
    alice = guild.add_member(111, "alice")
    bob = guild.add_member(222, "bob")
    thread = guild.add_channel(1055, "dev-thread", channel_type=discord.ChannelType.public_thread)

    cog = EventsCog(bot)
    dm_msg = SimpleNamespace(
        id=10003,
        channel=SimpleNamespace(id=999999),
        guild=None,
        author=alice,
        content="secret dm",
        attachments=[],
    )
    await cog.on_message(dm_msg)
    await cog.on_message(FakeMessage(10004, thread, bob, content="working in guild thread"))

    assert await db.activity.get_user_data(alice.id, guild.id) is None
    bob_row = await db.activity.get_user_data(bob.id, guild.id)
    assert bob_row is not None and bob_row["message_count"] == 1


async def test_scenario_103_alternating_short_chat_replies_are_not_suppressed(e2e_env, monkeypatch):
    bot, guild, db, refs = e2e_env
    alice = guild.add_member(111, "alice")
    now = datetime.datetime(2026, 12, 13, 12, 5, tzinfo=datetime.timezone.utc)
    monkeypatch.setattr("iris.services.activity.utc_now", lambda: now)

    cog = EventsCog(bot)
    for idx, text in enumerate(("gg", "ok", "gg"), start=10010):
        await cog.on_message(FakeMessage(idx, refs["general"], alice, content=text))

    row = await db.activity.get_user_data(alice.id, guild.id)
    assert row["message_count"] == 3


async def test_scenario_104_utf8_hungarian_and_custom_emoji_scoring_bounded(e2e_env):
    text = "Árvíztűrő tükörfúrógép beszélgetés <:kekw:123456789> mindenféle egyedi szóval"
    pts = ActivityProcessor.calculate_message_points(text)
    assert Config.POINTS_MESSAGE_BASE < pts <= Config.POINTS_MESSAGE_BASE + Config.POINTS_MESSAGE_MAX


async def test_scenario_105_peer_join_then_leave_splits_solo_peer_solo_slices(e2e_env, monkeypatch):
    bot, guild, db, refs = e2e_env
    alice = guild.add_member(111, "alice")
    bob = guild.add_member(222, "bob")

    t0 = datetime.datetime(2026, 12, 13, 13, 0, tzinfo=datetime.timezone.utc)
    now_ref = {"t": t0}
    monkeypatch.setattr("iris.services.voice_tracker.utc_now", lambda: now_ref["t"])

    b1, a1 = move_member_voice(alice, refs["voice1"], self_stream=True, self_video=True)
    await bot.voice_tracker.handle_voice_state_update(alice, b1, a1)

    now_ref["t"] = t0 + datetime.timedelta(minutes=10)
    b2, a2 = move_member_voice(bob, refs["voice1"])
    await bot.voice_tracker.handle_voice_state_update(bob, b2, a2)

    now_ref["t"] = t0 + datetime.timedelta(minutes=15)
    b2_out, a2_out = move_member_voice(bob, None)
    await bot.voice_tracker.handle_voice_state_update(bob, b2_out, a2_out)

    now_ref["t"] = t0 + datetime.timedelta(minutes=20)
    b1_out, a1_out = move_member_voice(alice, None)
    await bot.voice_tracker.handle_voice_state_update(alice, b1_out, a1_out)

    row = await db.activity.get_user_data(alice.id, guild.id)
    expected_pts = 5 * (Config.POINTS_VOICE + Config.POINTS_STREAM_BONUS + Config.POINTS_VIDEO_BONUS)
    assert abs(row["voice_minutes"] - 20.0) < 0.1
    assert abs(row["qualified_voice_minutes"] - 5.0) < 0.1
    assert abs(row["stream_minutes"] - 5.0) < 0.1
    assert abs(row["points_total"] - expected_pts) < 0.1


async def test_scenario_106_main_and_alt_together_without_third_peer_score_zero_and_no_self_overlap(e2e_env, monkeypatch):
    bot, guild, db, refs = e2e_env
    main_alice = guild.add_member(100, "main_alice")
    alt_alice = guild.add_member(200, "alt_alice")
    monkeypatch.setattr(Config, "USER_MAPPING", {alt_alice.id: main_alice.id})

    t0 = datetime.datetime(2026, 12, 13, 14, 0, tzinfo=datetime.timezone.utc)
    now_ref = {"t": t0}
    monkeypatch.setattr("iris.services.voice_tracker.utc_now", lambda: now_ref["t"])

    b1, a1 = move_member_voice(main_alice, refs["voice1"])
    await bot.voice_tracker.handle_voice_state_update(main_alice, b1, a1)
    b2, a2 = move_member_voice(alt_alice, refs["voice1"])
    await bot.voice_tracker.handle_voice_state_update(alt_alice, b2, a2)

    now_ref["t"] = t0 + datetime.timedelta(minutes=15)
    b1o, a1o = move_member_voice(main_alice, None)
    await bot.voice_tracker.handle_voice_state_update(main_alice, b1o, a1o)
    b2o, a2o = move_member_voice(alt_alice, None)
    await bot.voice_tracker.handle_voice_state_update(alt_alice, b2o, a2o)

    row = await db.activity.get_user_data(main_alice.id, guild.id)
    assert row["points_total"] == 0.0
    assert row["qualified_voice_minutes"] == 0.0
    assert (await db.activity.get_user_profile_bundle(main_alice.id, guild.id))["partners"] == []


async def test_scenario_107_stream_fallback_name_and_midstream_game_launch_splits_detail(e2e_env, monkeypatch):
    bot, guild, db, refs = e2e_env
    alice = guild.add_member(111, "alice")
    bob = guild.add_member(222, "bob")

    t0 = datetime.datetime(2026, 12, 13, 15, 0, tzinfo=datetime.timezone.utc)
    now_ref = {"t": t0}
    monkeypatch.setattr("iris.services.voice_tracker.utc_now", lambda: now_ref["t"])

    move_member_voice(bob, refs["voice1"])
    b1, a1 = move_member_voice(alice, refs["voice1"], self_stream=True)
    await bot.voice_tracker.handle_voice_state_update(alice, b1, a1)

    now_ref["t"] = t0 + datetime.timedelta(minutes=5)
    alice.activities = [_playing("World of Warcraft")]
    b2, a2 = move_member_voice(alice, refs["voice1"], self_stream=True)
    await bot.voice_tracker.handle_voice_state_update(alice, b2, a2)

    now_ref["t"] = t0 + datetime.timedelta(minutes=10)
    b3, a3 = move_member_voice(alice, None)
    await bot.voice_tracker.handle_voice_state_update(alice, b3, a3)

    streams = await db.voice.get_stream_history(guild.id, days=7)
    details = [s["stream_detail"] for s in streams]
    assert len(streams) == 2
    assert any(Config.DEFAULT_STREAM_NAME in d for d in details)
    assert any("World of Warcraft" in d for d in details)


async def test_scenario_108_startup_recovery_restores_solo_session_at_multiplier_zero(e2e_env, monkeypatch):
    bot, guild, db, refs = e2e_env
    alice = guild.add_member(111, "alice")

    t0 = datetime.datetime(2026, 12, 13, 16, 0, tzinfo=datetime.timezone.utc)
    now_ref = {"t": t0 + datetime.timedelta(minutes=10)}
    monkeypatch.setattr("iris.services.voice_tracker.utc_now", lambda: now_ref["t"])
    monkeypatch.setattr("iris.discord.cogs.events.utc_now", lambda: now_ref["t"])

    await db.voice.start_voice_session(alice.id, guild.id, refs["voice1"].id, t0, 0.0, False, "Voice")
    move_member_voice(alice, refs["voice1"])

    cog = EventsCog(bot)
    await cog.on_ready()

    sess = bot.voice_tracker.active_sessions[(guild.id, alice.id)]
    assert sess.multiplier == 0
    assert sess.is_streaming is False

    now_ref["t"] = t0 + datetime.timedelta(minutes=15)
    b, a = move_member_voice(alice, None)
    await bot.voice_tracker.handle_voice_state_update(alice, b, a)

    row = await db.activity.get_user_data(alice.id, guild.id)
    assert abs(row["voice_minutes"] - 15.0) < 0.1
    assert row["points_total"] == 0.0


async def test_scenario_109_basic_member_skips_excluded_roles_while_awarding_peer(e2e_env, monkeypatch):
    bot, guild, db, refs = e2e_env
    alice = guild.add_member(111, "alice", roles=[guild.default_role, refs["r_exempt"]])
    bob = guild.add_member(222, "bob")

    t0 = datetime.datetime(2026, 12, 13, 17, 0, tzinfo=datetime.timezone.utc)
    now_ref = {"t": t0}
    monkeypatch.setattr("iris.services.voice_tracker.utc_now", lambda: now_ref["t"])

    b1, a1 = move_member_voice(alice, refs["voice1"])
    await bot.voice_tracker.handle_voice_state_update(alice, b1, a1)
    b2, a2 = move_member_voice(bob, refs["voice1"])
    await bot.voice_tracker.handle_voice_state_update(bob, b2, a2)

    now_ref["t"] = t0 + datetime.timedelta(minutes=20)
    b1o, a1o = move_member_voice(alice, None)
    await bot.voice_tracker.handle_voice_state_update(alice, b1o, a1o)
    b2o, a2o = move_member_voice(bob, None)
    await bot.voice_tracker.handle_voice_state_update(bob, b2o, a2o)

    assert refs["r_basic"] not in alice.roles
    assert refs["r_basic"] in bob.roles


async def test_scenario_110_startup_batch_game_sync_reconciles_stale_and_assigns_roles(e2e_env, monkeypatch):
    bot, guild, db, refs = e2e_env
    r_wow = guild.add_role(4001, "WoW", position=2)
    r_dota = guild.add_role(4002, "Dota2", position=2)
    m1 = guild.add_member(111, "m1")
    m2 = guild.add_member(112, "m2")
    m3 = guild.add_member(113, "m3")
    m4 = guild.add_member(114, "m4")

    t_old = datetime.datetime(2026, 12, 13, 10, 0, tzinfo=datetime.timezone.utc)
    t_now = t_old + datetime.timedelta(minutes=12)
    monkeypatch.setattr("iris.services.game_tracker.utc_now", lambda: t_now)
    monkeypatch.setattr("iris.discord.cogs.events.utc_now", lambda: t_now)

    # m4 had an active Stellaris session before reconnect, now closed.
    await db.games.start_game_session(m4.id, guild.id, "Stellaris", t_old)
    bot.tracker.active_players[(m4.id, guild.id, "Stellaris")] = {m4.id}

    m1.activities = [_playing("World of Warcraft")]
    m2.activities = [_playing("World of Warcraft Classic")]
    m3.activities = [_playing("Dota 2")]
    m4.activities = []

    cog = EventsCog(bot)
    await cog.on_ready()

    assert r_wow in m1.roles and r_wow in m2.roles and r_dota in m3.roles
    assert (m4.id, guild.id, "Stellaris") not in bot.tracker.active_sessions
    db_active = await db.games.get_active_game_sessions()
    assert (m1.id, guild.id, "WoW") in db_active
    assert (m2.id, guild.id, "WoW") in db_active
    assert (m3.id, guild.id, "Dota2") in db_active
    m4_games = (await db.activity.get_user_profile_bundle(m4.id, guild.id))["top_games"]
    assert any(g["name"] == "Stellaris" and abs(g["minutes"] - 12.0) < 0.1 for g in m4_games)


async def test_scenario_111_creating_missing_game_role_later_clears_warning_and_assigns(e2e_env):
    bot, guild, db, refs = e2e_env
    alice = guild.add_member(111, "alice")
    alice.activities = [_playing("World of Warcraft")]

    await bot.tracker.handle_presence_update(
        SimpleNamespace(id=alice.id, bot=False, guild=guild, activities=[]),
        alice,
    )
    assert (guild.id, "WoW") in bot.tracker._missing_role_warned

    # Close game session, then admin creates the missing WoW role, and Alice relaunches.
    alice.activities = []
    await bot.tracker.handle_presence_update(
        SimpleNamespace(id=alice.id, bot=False, guild=guild, activities=[_playing("World of Warcraft")]),
        alice,
    )

    r_wow = guild.add_role(4001, "WoW", position=2)
    alice.activities = [_playing("World of Warcraft")]
    await bot.tracker.handle_presence_update(
        SimpleNamespace(id=alice.id, bot=False, guild=guild, activities=[]),
        alice,
    )

    assert r_wow in alice.roles
    assert (guild.id, "WoW") not in bot.tracker._missing_role_warned


async def test_scenario_112_custom_game_role_prefix_assigns_unconfigured_game_role(e2e_env, monkeypatch):
    bot, guild, db, refs = e2e_env
    monkeypatch.setattr(Config, "GAME_ROLE_PREFIX", "Player: ")
    r_hk = guild.add_role(4050, "Player: Hollow Knight", position=2)
    alice = guild.add_member(111, "alice")

    t0 = datetime.datetime(2026, 12, 13, 18, 0, tzinfo=datetime.timezone.utc)
    now_ref = {"t": t0}
    monkeypatch.setattr("iris.services.game_tracker.utc_now", lambda: now_ref["t"])

    alice.activities = [_playing("Hollow Knight")]
    await bot.tracker.handle_presence_update(
        SimpleNamespace(id=alice.id, bot=False, guild=guild, activities=[]),
        alice,
    )
    assert r_hk in alice.roles

    now_ref["t"] = t0 + datetime.timedelta(minutes=10)
    alice.activities = []
    await bot.tracker.handle_presence_update(
        SimpleNamespace(id=alice.id, bot=False, guild=guild, activities=[_playing("Hollow Knight")]),
        alice,
    )
    games = [g for g in await db.games.get_all_game_players(guild.id) if g["user_id"] == alice.id]
    assert games[0]["role_name"] == "Player: Hollow Knight" and abs(games[0]["total_minutes"] - 10.0) < 0.1


async def test_scenario_113_simultaneous_spotify_game_and_voice_stream_isolate_sessions(e2e_env, monkeypatch):
    bot, guild, db, refs = e2e_env
    guild.add_role(4001, "WoW", position=2)
    alice = guild.add_member(111, "alice")
    bob = guild.add_member(222, "bob")

    t0 = datetime.datetime(2026, 12, 13, 19, 0, tzinfo=datetime.timezone.utc)
    now_ref = {"t": t0}
    monkeypatch.setattr("iris.services.game_tracker.utc_now", lambda: now_ref["t"])
    monkeypatch.setattr("iris.services.voice_tracker.utc_now", lambda: now_ref["t"])

    move_member_voice(bob, refs["voice1"])
    b1, a1 = move_member_voice(alice, refs["voice1"], self_stream=True)
    await bot.voice_tracker.handle_voice_state_update(alice, b1, a1)

    alice.activities = [_playing("World of Warcraft"), _listening_spotify()]
    await bot.tracker.handle_presence_update(
        SimpleNamespace(id=alice.id, bot=False, guild=guild, activities=[]),
        alice,
    )

    now_ref["t"] = t0 + datetime.timedelta(minutes=10)
    alice.activities = [_playing("World of Warcraft")]
    await bot.tracker.handle_presence_update(
        SimpleNamespace(id=alice.id, bot=False, guild=guild, activities=[_playing("World of Warcraft"), _listening_spotify()]),
        alice,
    )

    now_ref["t"] = t0 + datetime.timedelta(minutes=20)
    alice.activities = []
    await bot.tracker.handle_presence_update(
        SimpleNamespace(id=alice.id, bot=False, guild=guild, activities=[_playing("World of Warcraft")]),
        alice,
    )

    now_ref["t"] = t0 + datetime.timedelta(minutes=30)
    b2, a2 = move_member_voice(alice, None)
    await bot.voice_tracker.handle_voice_state_update(alice, b2, a2)

    row = await db.activity.get_user_data(alice.id, guild.id)
    top_games = (await db.activity.get_user_profile_bundle(alice.id, guild.id))["top_games"]
    assert abs(row["spotify_minutes"] - 10.0) < 0.1
    assert abs(row["voice_minutes"] - 30.0) < 0.1
    assert abs(row["stream_minutes"] - 30.0) < 0.1
    assert abs(top_games[0]["minutes"] - 20.0) < 0.1


async def test_scenario_114_sub_6s_blip_does_not_refresh_last_played_while_valid_session_saves_role(e2e_env, monkeypatch):
    bot, guild, db, refs = e2e_env
    r_wow = guild.add_role(4001, "WoW", position=2)
    alice = guild.add_member(111, "alice", roles=[guild.default_role, r_wow])

    stale_ts = (datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(days=59)).replace(tzinfo=None)
    async with db.pool.acquire() as conn:
        await conn.execute(
            "INSERT INTO game_activity (user_id, guild_id, role_name, last_played, total_minutes, bot_assigned) VALUES ($1, $2, 'WoW', $3, 60, 1)",
            alice.id, guild.id, stale_ts,
        )

    t_base = datetime.datetime.now(datetime.timezone.utc)
    now_ref = {"t": t_base}
    monkeypatch.setattr("iris.services.game_tracker.utc_now", lambda: now_ref["t"])

    # Simulate pre-existing active session ending after 4s (< 0.1 min): ignored cleanly.
    bot.tracker.active_sessions[(alice.id, guild.id, "WoW")] = t_base
    await db.games.start_game_session(alice.id, guild.id, "WoW", t_base)
    now_ref["t"] = t_base + datetime.timedelta(seconds=4)
    await bot.tracker._stop_session(alice.id, guild.id, "WoW")

    inactive = await db.games.get_inactive_games(guild.id, days=Config.INACTIVE_GAME_DAYS)
    assert (alice.id, "WoW") in inactive

    # Real 15m session refreshes last_played -> spared by cleanup.
    now_ref["t"] = t_base + datetime.timedelta(minutes=1)
    bot.tracker.active_sessions[(alice.id, guild.id, "WoW")] = now_ref["t"]
    await db.games.start_game_session(alice.id, guild.id, "WoW", now_ref["t"])
    now_ref["t"] = t_base + datetime.timedelta(minutes=16)
    await bot.tracker._stop_session(alice.id, guild.id, "WoW")

    await bot.tracker.cleanup_inactive_roles(bot)
    assert r_wow in alice.roles

