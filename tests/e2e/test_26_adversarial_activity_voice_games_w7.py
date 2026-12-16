"""Wave 7 Adversarial E2E Scenarios (01 - 18): Activity, Voice, Games & Inactivity."""

import datetime
from types import SimpleNamespace

import discord

from iris.config import Config
from iris.discord.cogs.events import EventsCog
from iris.discord.cogs.presence import PresenceCog
from tests.e2e.fakes import FakeMessage, move_member_voice


def _act(atype: discord.ActivityType, name: str):
    return SimpleNamespace(type=atype, name=name)


# ---------------------------------------------------------------------------
# Feature 1: Message and reaction activity scoring (01 - 05)
# ---------------------------------------------------------------------------


async def test_w7_01_system_pin_and_thread_created_messages_do_not_score_chat(e2e_env):
    bot, guild, db, refs = e2e_env
    alice = guild.add_member(111, "alice")
    cog = EventsCog(bot)

    await cog.on_message(
        FakeMessage(7001, refs["general"], alice, content="", msg_type=discord.MessageType.pins_add)
    )
    await cog.on_message(
        FakeMessage(7002, refs["general"], alice, content="Discussion", msg_type=discord.MessageType.thread_created)
    )

    row = await db.activity.get_user_data(alice.id, guild.id)
    assert row is None or row["message_count"] == 0, (
        f"System messages (pins_add/thread_created) should not award chat points, got {row}"
    )


async def test_w7_02_sticker_only_message_with_empty_text_does_not_earn_text_points(e2e_env):
    bot, guild, db, refs = e2e_env
    bob = guild.add_member(222, "bob")
    cog = EventsCog(bot)

    sticker_msg = FakeMessage(7003, refs["general"], bob, content="")
    sticker_msg.stickers = [SimpleNamespace(id=9001, name="wave")]
    await cog.on_message(sticker_msg)

    row = await db.activity.get_user_data(bob.id, guild.id)
    assert row is None or row["message_count"] == 0, (
        f"Empty sticker-only message should not earn text message count/points, got {row}"
    )


async def test_w7_03_single_400_char_tracking_url_does_not_inflate_length_bonus(e2e_env):
    bot, guild, db, refs = e2e_env
    alice = guild.add_member(111, "alice")
    cog = EventsCog(bot)

    long_url = "https://example.com/path?" + ("param=value12345&" * 24)
    assert len(long_url) >= 350
    await cog.on_message(FakeMessage(7004, refs["general"], alice, content=long_url))

    row = await db.activity.get_user_data(alice.id, guild.id)
    assert row is not None
    # A single plain non-media URL should not earn maximum text-essay length bonus.
    max_fair_score = Config.POINTS_MESSAGE_BASE + 1.0
    assert row["points_total"] <= max_fair_score, (
        f"Single 400-char URL earned {row['points_total']} pts (max_fair={max_fair_score})"
    )


async def test_w7_04_unranked_db_member_with_buffered_messages_merges_db_plus_buffer_on_top(e2e_env):
    bot, guild, db, refs = e2e_env
    bob = guild.add_member(222, "bob")

    # Seed 35 higher-ranked users (1000..1034) so Bob (500 pts) falls outside DB fetch_limit=35.
    for i in range(35):
        uid = 5000 + i
        guild.add_member(uid, f"top_{i}")
        await db.activity.record_message_activity(uid, guild.id, refs["general"].id, points=1000.0 + i)
    await db.activity.record_message_activity(bob.id, guild.id, refs["general"].id, points=500.0)

    cog = EventsCog(bot)
    bot.activity_tracker.buffer.enabled = True
    try:
        await cog.on_message(FakeMessage(7005, refs["general"], bob, content="hello buffered world"))
        await cog.on_message(FakeMessage(7006, refs["general"], bob, content="second buffered message"))

        # Simulate Bob's combined total (500 DB + buffered) vs what StatsEngine folded in RAM:
        # Look at internal data passed to get_leaderboard: if Bob enters `data` with only buffered points (~2.6),
        # requesting with user=None vs user=bob would see mismatched points if buffer isn't added to DB base.
        # Even more directly: check Bob's profile via get_leaderboard(user=bob) vs uncached buffer fold.
        top_entries, bob_prof = await bot.engine.get_leaderboard(guild, user=bob, timeframe="alltime")
        assert bob_prof is not None and bob_prof.points > 502.0

        # Now seed Bob at rank 12 (500 pts) while top-11 are 1000+ and Bob has 600 buffered pts -> total 1100 (should be Top 10!)
        # With fetch_limit=35, let's test 40 users above Bob where Bob has 900 DB pts + 200 buffered pts = 1100 pts (real Top 10!).
        for i in range(5):
            uid = 5100 + i
            guild.add_member(uid, f"extra_top_{i}")
            await db.activity.record_message_activity(uid, guild.id, refs["general"].id, points=1050.0 + i)

        charlie = guild.add_member(333, "charlie")
        await db.activity.record_message_activity(charlie.id, guild.id, refs["general"].id, points=990.0)
        # Charlie is #41 in DB (outside fetch_limit=35), then gets 100 buffered points -> 1090 pts (real #1!).
        bot.activity_tracker.buffer.enqueue_activity(
            user_id=charlie.id,
            guild_id=guild.id,
            channel_id=refs["general"].id,
            now=datetime.datetime(2026, 6, 1, 12, 0, tzinfo=datetime.UTC),
            joined_at=charlie.joined_at,
            msg_inc=1,
            points_inc=100.0,
        )
        # Call /top (user=None, just like StatsCog.top!) before flush:
        top_before_flush, _ = await bot.engine.get_leaderboard(guild, user=None, timeframe="alltime")
        charlie_entry = next((e for e in top_before_flush if e.user_id == charlie.id), None)
        assert charlie_entry is not None and charlie_entry.points >= 1090.0, (
            f"Charlie (990 DB + 100 buffered = 1090) should lead Top 10, got {charlie_entry}"
        )
    finally:
        bot.activity_tracker.buffer.enabled = False


async def test_w7_05_reaction_in_uncached_archived_thread_credits_points_safely(e2e_env):
    bot, guild, db, refs = e2e_env
    alice = guild.add_member(111, "alice")
    cog = EventsCog(bot)

    uncached_thread_id = 888999
    assert guild.get_channel_or_thread(uncached_thread_id) is None

    await cog.on_raw_reaction_add(
        SimpleNamespace(
            guild_id=guild.id,
            channel_id=uncached_thread_id,
            user_id=alice.id,
            member=alice,
            message_id=7007,
            emoji="🔥",
        )
    )

    row = await db.activity.get_user_data(alice.id, guild.id)
    assert row is not None and row["reaction_count"] == 1
    assert row["points_total"] == Config.POINTS_REACTION
    async with db.pool.acquire() as conn:
        rx_rows = await conn.fetch("SELECT * FROM reaction_history WHERE guild_id = $1", guild.id)
    assert rx_rows == []


# ---------------------------------------------------------------------------
# Feature 2: Voice session lifecycle and peer qualification (06 - 10)
# ---------------------------------------------------------------------------


async def test_w7_06_self_deafened_peer_does_not_unlock_peer_points_or_basic_member(e2e_env, monkeypatch):
    bot, guild, db, refs = e2e_env
    alice = guild.add_member(111, "alice")
    bob = guild.add_member(222, "bob")

    t = {"now": datetime.datetime(2026, 6, 1, 12, 0, 0, tzinfo=datetime.UTC)}
    monkeypatch.setattr("iris.services.voice_tracker.utc_now", lambda: t["now"])
    monkeypatch.setattr("iris.db.repositories.voice.utc_now", lambda: t["now"])
    monkeypatch.setattr("iris.db.repositories.voice.utc_today", lambda: t["now"].date())

    cog = EventsCog(bot)
    b_a, a_a = move_member_voice(alice, refs["voice1"])
    await cog.on_voice_state_update(alice, b_a, a_a)

    # Bob joins already self-deafened: he cannot hear Alice.
    b_b, a_b = move_member_voice(bob, refs["voice1"], self_deaf=True)
    await cog.on_voice_state_update(bob, b_b, a_b)

    t["now"] += datetime.timedelta(minutes=20)
    b_a2, a_a2 = move_member_voice(alice, None)
    await cog.on_voice_state_update(alice, b_a2, a_a2)

    row = await db.activity.get_user_data(alice.id, guild.id)
    assert row is not None
    assert row["points_total"] == 0.0, f"Talking only to a deafened peer should earn 0 pts, got {row['points_total']}"
    assert row["qualified_voice_minutes"] == 0.0
    assert refs["r_basic"] not in alice.roles


async def test_w7_07_startup_reconcile_does_not_upgrade_solo_downtime_to_peer_multiplier(e2e_env, monkeypatch):
    bot, guild, db, refs = e2e_env
    alice = guild.add_member(111, "alice")
    bob = guild.add_member(222, "bob")

    t0 = datetime.datetime(2026, 6, 1, 10, 0, 0, tzinfo=datetime.UTC)
    t_boot = datetime.datetime(2026, 6, 1, 11, 0, 0, tzinfo=datetime.UTC)
    t_leave = datetime.datetime(2026, 6, 1, 11, 5, 0, tzinfo=datetime.UTC)
    t = {"now": t_boot}
    monkeypatch.setattr("iris.discord.cogs.events.utc_now", lambda: t["now"])
    monkeypatch.setattr("iris.services.voice_tracker.utc_now", lambda: t["now"])
    monkeypatch.setattr("iris.db.repositories.voice.utc_now", lambda: t["now"])
    monkeypatch.setattr("iris.db.repositories.voice.utc_today", lambda: t["now"].date())

    # Alice was solo in DB (multiplier=0.0) since 10:00 before crash.
    await db.voice.start_voice_session(alice.id, guild.id, refs["voice1"].id, t0, 0.0, False, "Solo", is_qualified=False)
    move_member_voice(alice, refs["voice1"])
    move_member_voice(bob, refs["voice1"])

    cog = EventsCog(bot)
    await cog.on_ready()

    t["now"] = t_leave
    b_a, a_a = move_member_voice(alice, None)
    await cog.on_voice_state_update(alice, b_a, a_a)

    row = await db.activity.get_user_data(alice.id, guild.id)
    assert row is not None
    # Only the ~5 mins after boot had Bob as a known peer (max ~10 pts), NOT all 65 mins (130 pts)!
    assert row["points_total"] <= 20.0, (
        f"Startup reconcile retroactively multiplied 60m solo downtime by 2x -> {row['points_total']} pts"
    )


async def test_w7_08_main_and_alt_in_separate_voice_channels_preserve_overlaps(e2e_env, monkeypatch):
    bot, guild, db, refs = e2e_env
    main = guild.add_member(111, "alice_main")
    alt = guild.add_member(112, "alice_alt")
    peer1 = guild.add_member(222, "peer1")
    peer2 = guild.add_member(333, "peer2")
    monkeypatch.setattr(Config, "USER_MAPPING", {alt.id: main.id})

    t = {"now": datetime.datetime(2026, 6, 1, 12, 0, 0, tzinfo=datetime.UTC)}
    monkeypatch.setattr("iris.services.voice_tracker.utc_now", lambda: t["now"])
    monkeypatch.setattr("iris.db.repositories.voice.utc_now", lambda: t["now"])
    monkeypatch.setattr("iris.db.repositories.voice.utc_today", lambda: t["now"].date())

    cog = EventsCog(bot)
    for m, ch, muted in [(main, refs["voice1"], True), (peer1, refs["voice1"], False), (peer2, refs["voice2"], False)]:
        b, a = move_member_voice(m, ch, self_mute=muted)
        await cog.on_voice_state_update(m, b, a)

    t["now"] += datetime.timedelta(minutes=5)
    b_alt, a_alt = move_member_voice(alt, refs["voice2"], self_mute=False)
    await cog.on_voice_state_update(alt, b_alt, a_alt)

    # Alt disconnects from voice2 after 10 minutes while Main stays in voice1 with peer1.
    t["now"] += datetime.timedelta(minutes=10)
    b_alt2, a_alt2 = move_member_voice(alt, None)
    await cog.on_voice_state_update(alt, b_alt2, a_alt2)

    async with db.pool.acquire() as conn:
        ov_p2 = await conn.fetchval(
            "SELECT SUM(overlap_minutes) FROM voice_overlaps WHERE user_id1 = $1 AND user_id2 = $2 AND guild_id = $3",
            main.id, peer2.id, guild.id,
        )
        ov_p1 = await conn.fetchval(
            "SELECT SUM(overlap_minutes) FROM voice_overlaps WHERE user_id1 = $1 AND user_id2 = $2 AND guild_id = $3",
            main.id, peer1.id, guild.id,
        )

    # Alt was in voice2 with peer2 for 10m; Main was in voice1 with peer1 for 15m.
    assert ov_p2 is not None and ov_p2 >= 9.9, f"Expected ~10m overlap with peer2 in voice2, got {ov_p2}"
    assert ov_p1 is not None and ov_p1 >= 4.9, f"Expected overlap with peer1 in voice1, got {ov_p1}"


async def test_w7_09_mod_moves_streamer_to_afk_and_member_returns(e2e_env, monkeypatch):
    bot, guild, db, refs = e2e_env
    alice = guild.add_member(111, "alice")
    bob = guild.add_member(222, "bob")

    t = {"now": datetime.datetime(2026, 6, 1, 12, 0, 0, tzinfo=datetime.UTC)}
    monkeypatch.setattr("iris.services.voice_tracker.utc_now", lambda: t["now"])
    monkeypatch.setattr("iris.db.repositories.voice.utc_now", lambda: t["now"])
    monkeypatch.setattr("iris.db.repositories.voice.utc_today", lambda: t["now"].date())

    cog = EventsCog(bot)
    b_b, a_b = move_member_voice(bob, refs["voice1"])
    await cog.on_voice_state_update(bob, b_b, a_b)
    b_a, a_a = move_member_voice(alice, refs["voice1"], self_stream=True)
    await cog.on_voice_state_update(alice, b_a, a_a)

    t["now"] += datetime.timedelta(minutes=15)
    # Moderator moves Alice to AFK.
    b_afk, a_afk = move_member_voice(alice, refs["afk"], self_stream=True)
    await cog.on_voice_state_update(alice, b_afk, a_afk)
    assert (guild.id, alice.id) not in bot.voice_tracker.active_sessions
    assert bot.voice_tracker.active_sessions[(guild.id, bob.id)].multiplier == 0

    t["now"] += datetime.timedelta(minutes=2)
    b_ret, a_ret = move_member_voice(alice, refs["voice1"], self_stream=True)
    await cog.on_voice_state_update(alice, b_ret, a_ret)
    assert bot.voice_tracker.active_sessions[(guild.id, alice.id)].is_streaming is True
    assert bot.voice_tracker.active_sessions[(guild.id, bob.id)].multiplier == Config.POINTS_VOICE

    t["now"] += datetime.timedelta(minutes=5)
    for m in (alice, bob):
        b_out, a_out = move_member_voice(m, None)
        await cog.on_voice_state_update(m, b_out, a_out)

    row_a = await db.activity.get_user_data(alice.id, guild.id)
    assert row_a is not None
    assert abs(row_a["stream_minutes"] - 20.0) < 0.01


async def test_w7_10_suppressed_stage_channel_listener_does_not_earn_speaking_qualification(e2e_env, monkeypatch):
    bot, guild, db, refs = e2e_env
    stage = guild.add_channel(2009, "Townhall Stage", channel_type=discord.ChannelType.stage_voice)
    speaker = guild.add_member(111, "speaker")
    listener = guild.add_member(222, "listener")

    t = {"now": datetime.datetime(2026, 6, 1, 12, 0, 0, tzinfo=datetime.UTC)}
    monkeypatch.setattr("iris.services.voice_tracker.utc_now", lambda: t["now"])
    monkeypatch.setattr("iris.db.repositories.voice.utc_now", lambda: t["now"])
    monkeypatch.setattr("iris.db.repositories.voice.utc_today", lambda: t["now"].date())

    cog = EventsCog(bot)
    # Speaker is unsuppressed; Listener is suppressed in Stage channel.
    b_s, a_s = move_member_voice(speaker, stage)
    a_s.suppress = False
    await cog.on_voice_state_update(speaker, b_s, a_s)

    b_l, a_l = move_member_voice(listener, stage)
    a_l.suppress = True
    await cog.on_voice_state_update(listener, b_l, a_l)

    t["now"] += datetime.timedelta(minutes=20)
    b_l2, a_l2 = move_member_voice(listener, None)
    await cog.on_voice_state_update(listener, b_l2, a_l2)

    row = await db.activity.get_user_data(listener.id, guild.id)
    assert row is not None
    assert row["qualified_voice_minutes"] == 0.0, (
        f"Suppressed Stage listener earned {row['qualified_voice_minutes']} qualified speaking mins"
    )
    assert refs["r_basic"] not in listener.roles


# ---------------------------------------------------------------------------
# Feature 3: Game tracking, Spotify, and bot presence rotation (11 - 14)
# ---------------------------------------------------------------------------


async def test_w7_11_disabling_activity_sharing_mid_game_persists_minutes_and_keeps_role(e2e_env, monkeypatch):
    bot, guild, db, refs = e2e_env
    r_dota = guild.add_role(3101, "Dota2")
    alice = guild.add_member(111, "alice")

    t = {"now": datetime.datetime(2026, 6, 1, 12, 0, 0, tzinfo=datetime.UTC)}
    monkeypatch.setattr("iris.services.game_tracker.utc_now", lambda: t["now"])
    monkeypatch.setattr("iris.db.repositories.games.utc_now", lambda: t["now"])
    monkeypatch.setattr("iris.db.repositories.games.utc_today", lambda: t["now"].date())

    cog = EventsCog(bot)
    before = SimpleNamespace(id=alice.id, bot=False, guild=guild, activities=[])
    alice.activities = [_act(discord.ActivityType.playing, "Dota 2")]
    await cog.on_presence_update(before, alice)
    assert r_dota in alice.roles

    t["now"] += datetime.timedelta(minutes=25)
    before2 = SimpleNamespace(id=alice.id, bot=False, guild=guild, activities=list(alice.activities))
    alice.activities = []
    await cog.on_presence_update(before2, alice)

    assert r_dota in alice.roles
    stats = await db.games.get_game_stats_report(guild.id, "alltime")
    assert len(stats) == 1 and stats[0]["display_name"] == "Dota2"
    assert abs(stats[0]["total_minutes"] - 25.0) < 0.01


async def test_w7_12_overlapping_substring_rule_does_not_misclassify_trust_as_rust(e2e_env, monkeypatch):
    bot, guild, db, refs = e2e_env
    r_rust = guild.add_role(3102, "Rust")
    r_mc = guild.add_role(3103, "Minecraft")
    monkeypatch.setattr(Config, "DEFAULT_GAMES", {"rust": "Rust", "minecraft": "Minecraft"})

    alice = guild.add_member(111, "alice")
    bob = guild.add_member(222, "bob")
    cog = EventsCog(bot)

    before_b = SimpleNamespace(id=bob.id, bot=False, guild=guild, activities=[])
    bob.activities = [_act(discord.ActivityType.playing, "Trust Simulator")]
    await cog.on_presence_update(before_b, bob)

    before_a = SimpleNamespace(id=alice.id, bot=False, guild=guild, activities=[])
    alice.activities = [_act(discord.ActivityType.playing, "Minecraft Dungeons")]
    await cog.on_presence_update(before_a, alice)

    assert r_rust not in bob.roles, "'Trust Simulator' falsely matched substring rule 'rust'"
    assert r_mc in alice.roles


async def test_w7_13_departed_main_still_cleans_inactive_game_role_from_remaining_alt(e2e_env, monkeypatch):
    bot, guild, db, refs = e2e_env
    r_wow = guild.add_role(3104, "WoW")
    main = guild.add_member(111, "main_user")
    alt = guild.add_member(112, "alt_user")
    monkeypatch.setattr(Config, "USER_MAPPING", {alt.id: main.id})

    cog = EventsCog(bot)
    before = SimpleNamespace(id=main.id, bot=False, guild=guild, activities=[])
    main.activities = [_act(discord.ActivityType.playing, "World of Warcraft")]
    await cog.on_presence_update(before, main)
    assert r_wow in main.roles and r_wow in alt.roles

    # Main leaves guild; 31 days later cleanup runs.
    guild.members.remove(main)
    async with db.pool.acquire() as conn:
        old_ts = (datetime.datetime.now(datetime.UTC) - datetime.timedelta(days=31)).replace(tzinfo=None).isoformat(sep=" ")
        await conn.execute(
            "UPDATE game_activity SET last_played = $1 WHERE user_id = $2 AND guild_id = $3",
            old_ts, main.id, guild.id,
        )

    await bot.tracker.cleanup_inactive_roles(bot)
    assert r_wow not in alt.roles, "Alt kept stale game role forever after Main departed"


async def test_w7_14_presence_rotation_handles_retired_elite_category_in_db(e2e_env, monkeypatch):
    bot, guild, db, refs = e2e_env
    alice = guild.add_member(111, "alice")
    await db.elites.log_elite_wins_batch([(alice.id, guild.id, "retired_old_category", datetime.date(2026, 5, 1))])

    monkeypatch.setattr(Config, "PRESENCE_ROTATION", ["elites"])
    pres = PresenceCog(bot)
    await pres.presence_task.coro(pres)

    assert len(bot.presence_history) == 1
    assert bot.presence_history[0].name


# ---------------------------------------------------------------------------
# Feature 4: Inactivity transitions and Basic Member lifecycle (15 - 18)
# ---------------------------------------------------------------------------


async def test_w7_15_silent_lurker_transitions_to_stage1_after_threshold(e2e_env, monkeypatch):
    bot, guild, db, refs = e2e_env
    charlie = guild.add_member(333, "charlie", joined_at=datetime.datetime(2026, 5, 1, tzinfo=datetime.UTC))
    events_cog = EventsCog(bot)

    t_join = datetime.datetime(2026, 5, 1, 12, 0, tzinfo=datetime.UTC)
    t_now = {"now": t_join}
    monkeypatch.setattr("iris.db.repositories.activity.utc_now", lambda: t_now["now"])
    await events_cog.on_member_join(charlie)

    t_sweep = t_join + datetime.timedelta(days=Config.STAGE_1_DAYS + 1)
    t_now["now"] = t_sweep
    monkeypatch.setattr("iris.services.inactivity.utc_now", lambda: t_sweep)
    await bot.inactivity.run_inactivity_check([guild])

    assert refs["r_s1"] in charlie.roles


async def test_w7_16_stage1_member_joining_voice_self_deafened_remains_stage1(e2e_env):
    bot, guild, db, refs = e2e_env
    alice = guild.add_member(111, "alice", roles=[guild.default_role, refs["r_s1"]])
    await db.activity.update_activity(alice.id, guild.id)

    cog = EventsCog(bot)
    b, a = move_member_voice(alice, refs["voice1"], self_deaf=True)
    await cog.on_voice_state_update(alice, b, a)
    b2, a2 = move_member_voice(alice, None)
    await cog.on_voice_state_update(alice, b2, a2)

    assert refs["r_s1"] in alice.roles
    assert refs["r_s2"] not in alice.roles
    assert await db.activity.get_returned_at(alice.id, guild.id) is None


async def test_w7_17_manual_stage1_removal_reconciles_on_next_inactivity_sweep(e2e_env, monkeypatch):
    bot, guild, db, refs = e2e_env
    alice = guild.add_member(111, "alice", roles=[guild.default_role, refs["r_s1"]])
    old_active = datetime.datetime(2026, 5, 1, 12, 0, tzinfo=datetime.UTC)
    now = old_active + datetime.timedelta(days=20)
    monkeypatch.setattr("iris.db.repositories.activity.utc_now", lambda: old_active)
    await db.activity.update_activity(alice.id, guild.id)
    await db.activity.set_returned_at(alice.id, guild.id, old_active)

    # Moderator manually strips Stage 1 role without Alice chatting.
    await alice.remove_roles(refs["r_s1"])
    assert refs["r_s1"] not in alice.roles

    monkeypatch.setattr("iris.services.inactivity.utc_now", lambda: now)
    await bot.inactivity.run_inactivity_check([guild])

    assert refs["r_s1"] in alice.roles
    assert await db.activity.get_returned_at(alice.id, guild.id) is None


async def test_w7_18_muted_then_unmuted_peer_call_awards_basic_member_only_after_unmuted_threshold(e2e_env, monkeypatch):
    bot, guild, db, refs = e2e_env
    bob = guild.add_member(222, "bob")
    peer = guild.add_member(333, "peer")

    t = {"now": datetime.datetime(2026, 6, 1, 12, 0, 0, tzinfo=datetime.UTC)}
    monkeypatch.setattr("iris.services.voice_tracker.utc_now", lambda: t["now"])
    monkeypatch.setattr("iris.db.repositories.voice.utc_now", lambda: t["now"])
    monkeypatch.setattr("iris.db.repositories.voice.utc_today", lambda: t["now"].date())

    cog = EventsCog(bot)
    b_p, a_p = move_member_voice(peer, refs["voice1"])
    await cog.on_voice_state_update(peer, b_p, a_p)

    b_b, a_b = move_member_voice(bob, refs["voice1"], self_mute=True)
    await cog.on_voice_state_update(bob, b_b, a_b)

    t["now"] += datetime.timedelta(minutes=30)
    # Bob unmutes -> 30m muted segment finalizes (0 qualified minutes!).
    b_b2, a_b2 = move_member_voice(bob, refs["voice1"], self_mute=False)
    await cog.on_voice_state_update(bob, b_b2, a_b2)
    assert refs["r_basic"] not in bob.roles

    t["now"] += datetime.timedelta(minutes=16)
    b_b3, a_b3 = move_member_voice(bob, None)
    await cog.on_voice_state_update(bob, b_b3, a_b3)
    assert refs["r_basic"] in bob.roles
    row = await db.activity.get_user_data(bob.id, guild.id)
    assert row is not None
    assert abs(row["voice_minutes"] - 46.0) < 0.01
    assert abs(row["qualified_voice_minutes"] - 16.0) < 0.01
