"""Wave 6 Adversarial E2E Workflow Scenarios (01 - 16): Activity, Voice, Inactivity & Games."""

import asyncio
import datetime
from types import SimpleNamespace

import discord

from iris.config import Config
from iris.discord.cogs.events import EventsCog
from iris.discord.cogs.presence import PresenceCog
from iris.services.game_tracker import GameTracker
from tests.e2e.fakes import FakeMessage, move_member_voice


def _act(atype: discord.ActivityType, name: str):
    return SimpleNamespace(type=atype, name=name)


def _spotify(title: str):
    return SimpleNamespace(type=discord.ActivityType.listening, name="Spotify", title=title)


# ---------------------------------------------------------------------------
# Feature: Message Activity Scoring, Anti-Spam, and Buffering (01 - 04)
# ---------------------------------------------------------------------------


async def test_w6_01_duplicate_message_regains_points_after_window_expires(e2e_env, monkeypatch):
    bot, guild, db, refs = e2e_env
    alice = guild.add_member(111, "alice")
    cog = EventsCog(bot)

    t = {"now": datetime.datetime(2026, 6, 1, 12, 0, 0, tzinfo=datetime.UTC)}
    monkeypatch.setattr("iris.services.activity.utc_now", lambda: t["now"])

    await cog.on_message(FakeMessage(1001, refs["general"], alice, content="gg"))
    row1 = await db.activity.get_user_data(alice.id, guild.id)
    assert row1 is not None and row1["message_count"] == 1

    t["now"] += datetime.timedelta(seconds=10)
    await cog.on_message(FakeMessage(1002, refs["general"], alice, content="gg"))
    row2 = await db.activity.get_user_data(alice.id, guild.id)
    assert row2 is not None and row2["message_count"] == 1

    t["now"] += datetime.timedelta(seconds=Config.MESSAGE_DUPLICATE_WINDOW_SECONDS + 1)
    await cog.on_message(FakeMessage(1003, refs["general"], alice, content="gg"))
    row3 = await db.activity.get_user_data(alice.id, guild.id)
    assert row3 is not None and row3["message_count"] == 2
    assert row3["points_total"] > row1["points_total"]


async def test_w6_02_main_and_alt_share_duplicate_message_and_reaction_cooldown(e2e_env, monkeypatch):
    bot, guild, db, refs = e2e_env
    alice_main = guild.add_member(111, "alice_main")
    alice_alt = guild.add_member(112, "alice_alt")
    bob = guild.add_member(222, "bob")
    monkeypatch.setattr(Config, "USER_MAPPING", {alice_alt.id: alice_main.id})

    t = {"now": datetime.datetime(2026, 6, 1, 12, 0, 0, tzinfo=datetime.UTC)}
    monkeypatch.setattr("iris.services.activity.utc_now", lambda: t["now"])

    p1 = FakeMessage(1010, refs["general"], bob, content="first post")
    p2 = FakeMessage(1011, refs["general"], bob, content="second post")
    refs["general"].messages.extend([p1, p2])

    cog = EventsCog(bot)
    await cog.on_message(FakeMessage(1012, refs["general"], alice_main, content="check this out"))
    await cog.on_raw_reaction_add(
        SimpleNamespace(
            guild_id=guild.id,
            channel_id=refs["general"].id,
            user_id=alice_main.id,
            member=alice_main,
            message_id=p1.id,
            emoji="🔥",
        )
    )

    t["now"] += datetime.timedelta(seconds=5)
    await cog.on_message(FakeMessage(1013, refs["general"], alice_alt, content="check this out"))
    await cog.on_raw_reaction_add(
        SimpleNamespace(
            guild_id=guild.id,
            channel_id=refs["general"].id,
            user_id=alice_alt.id,
            member=alice_alt,
            message_id=p2.id,
            emoji="🔥",
        )
    )

    row = await db.activity.get_user_data(alice_main.id, guild.id)
    assert row is not None
    assert row["message_count"] == 1
    assert row["reaction_count"] == 1
    assert await db.activity.get_user_data(alice_alt.id, guild.id) is None


async def test_w6_03_reacting_to_bot_announcement_awards_points_without_reaction_history(e2e_env):
    bot, guild, db, refs = e2e_env
    alice = guild.add_member(111, "alice")
    webhook_bot = guild.add_member(888, "announcer_bot", bot=True)
    bot_post = FakeMessage(1020, refs["general"], webhook_bot, content="Server maintenance at 18:00")
    refs["general"].messages.append(bot_post)

    cog = EventsCog(bot)
    await cog.on_raw_reaction_add(
        SimpleNamespace(
            guild_id=guild.id,
            channel_id=refs["general"].id,
            user_id=alice.id,
            member=alice,
            message_id=bot_post.id,
            emoji="👍",
        )
    )

    row = await db.activity.get_user_data(alice.id, guild.id)
    assert row is not None and row["reaction_count"] == 1
    assert row["points_total"] == Config.POINTS_REACTION
    async with db.pool.acquire() as conn:
        rx_rows = await conn.fetch("SELECT * FROM reaction_history WHERE guild_id = $1", guild.id)
    assert rx_rows == []


async def test_w6_04_burst_exceeding_batch_size_auto_flushes_cleanly_with_concurrent_me(e2e_env):
    bot, guild, db, refs = e2e_env
    alice = guild.add_member(111, "alice")
    cog = EventsCog(bot)
    await cog.cog_load()
    try:
        for i in range(26):
            await cog.on_message(
                FakeMessage(1030 + i, refs["general"], alice, content=f"unique message number {i}")
            )

        bundle, _ = await asyncio.gather(
            bot.engine.get_full_profile_bundle(guild, alice),
            bot.activity_tracker.buffer.flush(),
        )
        assert bundle["profile"].message_count == 26
        row = await db.activity.get_user_data(alice.id, guild.id)
        assert row is not None and row["message_count"] == 26
    finally:
        await cog.cog_unload()


# ---------------------------------------------------------------------------
# Feature: Voice Tracking, Multi-Account Tiers, and Overlaps (05 - 08)
# ---------------------------------------------------------------------------


async def test_w6_05_turning_off_camera_while_keeping_stream_splits_video_bonus(e2e_env, monkeypatch):
    bot, guild, db, refs = e2e_env
    alice = guild.add_member(111, "alice")
    bob = guild.add_member(222, "bob")

    t = {"now": datetime.datetime(2026, 6, 1, 12, 0, 0, tzinfo=datetime.UTC)}
    monkeypatch.setattr("iris.services.voice_tracker.utc_now", lambda: t["now"])
    monkeypatch.setattr("iris.db.repositories.voice.utc_now", lambda: t["now"])

    cog = EventsCog(bot)
    b1, a1 = move_member_voice(alice, refs["voice1"], self_stream=True, self_video=True)
    await cog.on_voice_state_update(alice, b1, a1)
    b2, a2 = move_member_voice(bob, refs["voice1"])
    await cog.on_voice_state_update(bob, b2, a2)

    t["now"] += datetime.timedelta(minutes=10)
    b3, a3 = move_member_voice(alice, refs["voice1"], self_stream=True, self_video=False)
    await cog.on_voice_state_update(alice, b3, a3)
    sess = bot.voice_tracker.active_sessions[(guild.id, alice.id)]
    assert sess.is_streaming is True
    assert sess.multiplier == Config.POINTS_VOICE + Config.POINTS_STREAM_BONUS

    t["now"] += datetime.timedelta(minutes=10)
    b4, a4 = move_member_voice(alice, None)
    await cog.on_voice_state_update(alice, b4, a4)

    expected_pts = (
        10.0 * (Config.POINTS_VOICE + Config.POINTS_STREAM_BONUS + Config.POINTS_VIDEO_BONUS)
        + 10.0 * (Config.POINTS_VOICE + Config.POINTS_STREAM_BONUS)
    )
    row = await db.activity.get_user_data(alice.id, guild.id)
    assert row is not None
    assert round(row["voice_minutes"], 2) == 20.0
    assert round(row["stream_minutes"], 2) == 20.0
    assert round(row["points_total"], 2) == round(expected_pts, 2)


async def test_w6_06_hopping_from_two_person_call_to_populated_room_updates_both(e2e_env, monkeypatch):
    bot, guild, db, refs = e2e_env
    alice = guild.add_member(111, "alice")
    bob = guild.add_member(222, "bob")
    charlie = guild.add_member(333, "charlie")
    dave = guild.add_member(444, "dave")

    t = {"now": datetime.datetime(2026, 6, 1, 12, 0, 0, tzinfo=datetime.UTC)}
    monkeypatch.setattr("iris.services.voice_tracker.utc_now", lambda: t["now"])
    monkeypatch.setattr("iris.db.repositories.voice.utc_now", lambda: t["now"])
    monkeypatch.setattr("iris.db.repositories.voice.utc_today", lambda: t["now"].date())

    cog = EventsCog(bot)
    for m, ch in ((alice, refs["voice1"]), (bob, refs["voice1"]), (charlie, refs["voice2"]), (dave, refs["voice2"])):
        b, a = move_member_voice(m, ch)
        await cog.on_voice_state_update(m, b, a)

    t["now"] += datetime.timedelta(minutes=10)
    b_hop, a_hop = move_member_voice(alice, refs["voice2"])
    await cog.on_voice_state_update(alice, b_hop, a_hop)

    assert bot.voice_tracker.active_sessions[(guild.id, bob.id)].multiplier == 0
    assert bot.voice_tracker.active_sessions[(guild.id, charlie.id)].multiplier == Config.POINTS_VOICE
    assert bot.voice_tracker.active_sessions[(guild.id, dave.id)].multiplier == Config.POINTS_VOICE

    async with db.pool.acquire() as conn:
        ov_v1 = await conn.fetchval(
            "SELECT overlap_minutes FROM voice_overlaps WHERE user_id1 = $1 AND user_id2 = $2 AND guild_id = $3",
            alice.id,
            bob.id,
            guild.id,
        )
        v2_sessions = await conn.fetch(
            "SELECT * FROM voice_sessions WHERE guild_id = $1 AND user_id IN ($2, $3)",
            guild.id,
            charlie.id,
            dave.id,
        )
    assert round(float(ov_v1 or 0), 2) == 10.0
    assert v2_sessions == []


async def test_w6_07_instant_zero_minute_voice_join_leave_leaves_no_phantom_session(e2e_env, monkeypatch):
    bot, guild, db, refs = e2e_env
    alice = guild.add_member(111, "alice")
    bob = guild.add_member(222, "bob")

    fixed_now = datetime.datetime(2026, 6, 1, 12, 0, 0, tzinfo=datetime.UTC)
    monkeypatch.setattr("iris.services.voice_tracker.utc_now", lambda: fixed_now)
    monkeypatch.setattr("iris.db.repositories.voice.utc_now", lambda: fixed_now)

    cog = EventsCog(bot)
    b_bob, a_bob = move_member_voice(bob, refs["voice1"])
    await cog.on_voice_state_update(bob, b_bob, a_bob)

    b_in, a_in = move_member_voice(alice, refs["voice1"])
    await cog.on_voice_state_update(alice, b_in, a_in)
    b_out, a_out = move_member_voice(alice, None)
    await cog.on_voice_state_update(alice, b_out, a_out)

    assert (guild.id, alice.id) not in bot.voice_tracker.active_sessions
    db_sessions = await db.voice.get_active_voice_sessions()
    assert (guild.id, alice.id) not in db_sessions
    async with db.pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT * FROM voice_sessions WHERE guild_id = $1 AND user_id = $2",
            guild.id,
            alice.id,
        )
    assert rows == []
    assert refs["r_basic"] not in alice.roles


async def test_w6_08_main_leaving_while_muted_alt_stays_continues_session_at_muted_tier(e2e_env, monkeypatch):
    bot, guild, db, refs = e2e_env
    alice_main = guild.add_member(111, "alice_main")
    alice_alt = guild.add_member(112, "alice_alt")
    bob = guild.add_member(222, "bob")
    monkeypatch.setattr(Config, "USER_MAPPING", {alice_alt.id: alice_main.id})

    t = {"now": datetime.datetime(2026, 6, 1, 12, 0, 0, tzinfo=datetime.UTC)}
    monkeypatch.setattr("iris.services.voice_tracker.utc_now", lambda: t["now"])
    monkeypatch.setattr("iris.db.repositories.voice.utc_now", lambda: t["now"])

    cog = EventsCog(bot)
    for m, muted in ((bob, False), (alice_main, False), (alice_alt, True)):
        b, a = move_member_voice(m, refs["voice1"], self_mute=muted)
        await cog.on_voice_state_update(m, b, a)

    t["now"] += datetime.timedelta(minutes=10)
    b_leave, a_leave = move_member_voice(alice_main, None)
    await cog.on_voice_state_update(alice_main, b_leave, a_leave)

    sess = bot.voice_tracker.active_sessions.get((guild.id, alice_main.id))
    assert sess is not None
    assert sess.multiplier == 1
    db_sess = (await db.voice.get_active_voice_sessions()).get((guild.id, alice_main.id))
    assert db_sess is not None and db_sess["channel_id"] == refs["voice1"].id

    t["now"] += datetime.timedelta(minutes=10)
    b_alt_leave, a_alt_leave = move_member_voice(alice_alt, None)
    await cog.on_voice_state_update(alice_alt, b_alt_leave, a_alt_leave)

    row = await db.activity.get_user_data(alice_main.id, guild.id)
    assert row is not None
    assert round(row["voice_minutes"], 2) == 20.0
    assert round(row["points_total"], 2) == round(10.0 * Config.POINTS_VOICE + 10.0 * 1.0, 2)


# ---------------------------------------------------------------------------
# Feature: Inactivity Stage Transitions and Basic Member Awards (09 - 12)
# ---------------------------------------------------------------------------


async def test_w6_09_stage1_voice_then_chat_within_60s_keeps_stage2_grace_and_returned_at(e2e_env, monkeypatch):
    bot, guild, db, refs = e2e_env
    alice = guild.add_member(111, "alice", roles=[guild.default_role, refs["r_s1"]])
    bob = guild.add_member(222, "bob")

    t0 = datetime.datetime(2026, 6, 1, 12, 0, 0, tzinfo=datetime.UTC)
    t = {"now": t0}
    monkeypatch.setattr("iris.services.inactivity.utc_now", lambda: t["now"])
    monkeypatch.setattr("iris.services.activity.utc_now", lambda: t["now"])
    monkeypatch.setattr("iris.services.voice_tracker.utc_now", lambda: t["now"])

    cog = EventsCog(bot)
    b_bob, a_bob = move_member_voice(bob, refs["voice1"])
    await cog.on_voice_state_update(bob, b_bob, a_bob)
    b_in, a_in = move_member_voice(alice, refs["voice1"])
    await cog.on_voice_state_update(alice, b_in, a_in)

    assert refs["r_s1"] not in alice.roles and refs["r_s2"] in alice.roles
    ret1 = await db.activity.get_returned_at(alice.id, guild.id)
    assert ret1 is not None

    t["now"] = t0 + datetime.timedelta(seconds=30)
    b_out, a_out = move_member_voice(alice, None)
    await cog.on_voice_state_update(alice, b_out, a_out)

    t["now"] = t0 + datetime.timedelta(seconds=50)
    await cog.on_message(FakeMessage(1090, refs["general"], alice, content="still within 60s"))

    assert refs["r_s2"] in alice.roles
    ret2 = await db.activity.get_returned_at(alice.id, guild.id)
    assert ret2 == ret1


async def test_w6_10_basic_member_re_awarded_after_leaving_and_rejoining_guild(e2e_env, monkeypatch):
    bot, guild, db, refs = e2e_env
    alice = guild.add_member(111, "alice", roles=[guild.default_role, refs["r_basic"]])
    bob = guild.add_member(222, "bob")

    t = {"now": datetime.datetime(2026, 6, 1, 12, 0, 0, tzinfo=datetime.UTC)}
    monkeypatch.setattr("iris.services.voice_tracker.utc_now", lambda: t["now"])
    monkeypatch.setattr("iris.db.repositories.voice.utc_now", lambda: t["now"])

    cog = EventsCog(bot)
    await db.activity.add_voice_minutes(alice.id, guild.id, refs["voice1"].id, 30.0, is_qualified=True)

    # Alice leaves guild (Discord clears roles) and rejoins later.
    await cog.on_member_remove(alice)
    alice.roles = [guild.default_role]
    await cog.on_member_join(alice)
    assert refs["r_basic"] not in alice.roles

    b_bob, a_bob = move_member_voice(bob, refs["voice1"])
    await cog.on_voice_state_update(bob, b_bob, a_bob)
    b_in, a_in = move_member_voice(alice, refs["voice1"])
    await cog.on_voice_state_update(alice, b_in, a_in)

    t["now"] += datetime.timedelta(minutes=2)
    b_out, a_out = move_member_voice(alice, None)
    await cog.on_voice_state_update(alice, b_out, a_out)

    assert refs["r_basic"] in alice.roles
    role_logs = await db.history.get_role_history(guild.id, limit=10)
    assert any(r[0] == alice.id and r[1] == refs["r_basic"].name and r[2] == "ADDED" for r in role_logs)


async def test_w6_11_stage2_grace_clears_from_postgres_when_in_memory_cache_is_cold_after_restart(e2e_env, monkeypatch):
    bot, guild, db, refs = e2e_env
    alice = guild.add_member(111, "alice", roles=[guild.default_role, refs["r_s2"]])
    returned_at = datetime.datetime(2026, 6, 1, 10, 0, 0, tzinfo=datetime.UTC)
    await db.activity.update_activity(alice.id, guild.id)
    await db.activity.set_returned_at(alice.id, guild.id, returned_at)

    # Simulate cold InactivityService cache after process restart.
    assert (guild.id, alice.id) not in bot.inactivity._stage2_returned_at
    after_2h = returned_at + datetime.timedelta(hours=2)
    monkeypatch.setattr("iris.services.inactivity.utc_now", lambda: after_2h)
    monkeypatch.setattr("iris.services.activity.utc_now", lambda: after_2h)

    cog = EventsCog(bot)
    await cog.on_message(FakeMessage(1110, refs["general"], alice, content="back after restart"))

    assert refs["r_s2"] not in alice.roles
    assert await db.activity.get_returned_at(alice.id, guild.id) is None


async def test_w6_12_stage1_member_chatting_only_in_excluded_channel_remains_inactive(e2e_env):
    bot, guild, db, refs = e2e_env
    alice = guild.add_member(111, "alice", roles=[guild.default_role, refs["r_s1"]])
    old_ts = (datetime.datetime.now(datetime.UTC) - datetime.timedelta(days=20)).replace(tzinfo=None)
    async with db.pool.acquire() as conn:
        await conn.execute(
            "INSERT INTO user_activity (user_id, guild_id, last_active) VALUES ($1, $2, $3)",
            alice.id,
            guild.id,
            old_ts,
        )

    cog = EventsCog(bot)
    await cog.on_message(FakeMessage(1120, refs["excluded"], alice, content="bot command in excluded"))
    await bot.inactivity.run_inactivity_check([guild])

    assert refs["r_s1"] in alice.roles
    assert refs["r_s2"] not in alice.roles
    row = await db.activity.get_user_data(alice.id, guild.id)
    assert row is not None and row["last_active"] == old_ts


# ---------------------------------------------------------------------------
# Feature: Game & Spotify Presence Tracking (13 - 16)
# ---------------------------------------------------------------------------


async def test_w6_13_switching_games_during_downtime_finalizes_old_and_starts_new_on_boot(e2e_env, monkeypatch):
    bot, guild, db, refs = e2e_env
    alice = guild.add_member(111, "alice")
    r_dota = guild.add_role(6001, "Dota2", position=2)
    r_wow = guild.add_role(6002, "WoW", position=2)

    t0 = datetime.datetime(2026, 6, 1, 12, 0, 0, tzinfo=datetime.UTC)
    await db.games.start_game_session(alice.id, guild.id, "Dota2", t0)

    t1 = t0 + datetime.timedelta(minutes=25)
    monkeypatch.setattr("iris.services.game_tracker.utc_now", lambda: t1)

    alice.activities = [_act(discord.ActivityType.playing, "World of Warcraft")]
    tracker = GameTracker(db, bot)
    await tracker.load_franchises()
    await tracker.sync_guild_games_on_ready(guild, [alice])

    assert (alice.id, guild.id, "Dota2") not in tracker.active_sessions
    assert (alice.id, guild.id, "WoW") in tracker.active_sessions
    assert r_wow in alice.roles and r_dota not in alice.roles

    report = await db.games.get_game_stats_report(guild.id, "alltime")
    dota_row = next((r for r in report if r["display_name"] == "Dota2"), None)
    assert dota_row is not None and round(float(dota_row["total_minutes"]), 2) == 25.0


async def test_w6_14_custom_status_change_preserves_running_game_and_spotify_sessions(e2e_env, monkeypatch):
    bot, guild, db, _refs = e2e_env
    alice = guild.add_member(111, "alice")
    guild.add_role(6002, "WoW", position=2)

    t0 = datetime.datetime(2026, 6, 1, 12, 0, 0, tzinfo=datetime.UTC)
    t = {"now": t0}
    monkeypatch.setattr("iris.services.game_tracker.utc_now", lambda: t["now"])

    cog = EventsCog(bot)
    base_acts = [_act(discord.ActivityType.playing, "World of Warcraft"), _spotify("Track A")]
    before0 = SimpleNamespace(id=alice.id, bot=False, guild=guild, activities=[])
    alice.activities = list(base_acts)
    await cog.on_presence_update(before0, alice)

    t["now"] = t0 + datetime.timedelta(minutes=12)
    before1 = SimpleNamespace(id=alice.id, bot=False, guild=guild, activities=list(base_acts))
    alice.activities = [*base_acts, _act(discord.ActivityType.custom, "Chilling")]
    await cog.on_presence_update(before1, alice)

    assert bot.tracker.active_sessions[(alice.id, guild.id, "WoW")] == t0
    assert bot.tracker.active_sessions[(alice.id, guild.id, "Spotify")] == t0
    assert await db.activity.get_user_data(alice.id, guild.id) is None


async def test_w6_15_resuming_game_after_30_day_cleanup_reassigns_role_and_accumulates_minutes(e2e_env, monkeypatch):
    bot, guild, db, _refs = e2e_env
    alice = guild.add_member(111, "alice")
    r_wow = guild.add_role(6002, "WoW", position=2)

    old_ts = (datetime.datetime.now(datetime.UTC) - datetime.timedelta(days=35)).replace(tzinfo=None)
    async with db.pool.acquire() as conn:
        await conn.execute(
            "INSERT INTO game_activity (user_id, guild_id, role_name, last_played, total_minutes, bot_assigned) VALUES ($1, $2, $3, $4, $5, $6)",
            alice.id,
            guild.id,
            "WoW",
            old_ts,
            120.0,
            1,
        )
    alice.roles.append(r_wow)

    cog = EventsCog(bot)
    await cog.cleanup_inactive_roles_task.coro(cog)
    assert r_wow not in alice.roles

    t0 = datetime.datetime.now(datetime.UTC)
    t = {"now": t0}
    monkeypatch.setattr("iris.services.game_tracker.utc_now", lambda: t["now"])
    before = SimpleNamespace(id=alice.id, bot=False, guild=guild, activities=[])
    alice.activities = [_act(discord.ActivityType.playing, "World of Warcraft")]
    await cog.on_presence_update(before, alice)
    assert r_wow in alice.roles

    t["now"] = t0 + datetime.timedelta(minutes=15)
    before_stop = SimpleNamespace(id=alice.id, bot=False, guild=guild, activities=list(alice.activities))
    alice.activities = []
    await cog.on_presence_update(before_stop, alice)

    players = await db.games.get_all_game_players(guild.id)
    wow_row = next(r for r in players if r["user_id"] == alice.id and r["role_name"] == "WoW")
    assert round(float(wow_row["total_minutes"]), 2) == 135.0
    history = await db.history.get_role_history(guild.id, limit=10)
    added_count = sum(1 for r in history if r[0] == alice.id and r[1] == "WoW" and r[2] == "ADDED")
    assert added_count == 1


async def test_w6_16_presence_games_cache_invalidates_immediately_on_games_epoch_bump(e2e_env, monkeypatch):
    bot, guild, db, _refs = e2e_env
    alice = guild.add_member(111, "alice")
    await db.games.add_game_minutes(alice.id, guild.id, "Dota2", 50.0)

    mono = {"now": 1000.0}
    monkeypatch.setattr("iris.discord.cogs.presence.time.monotonic", lambda: mono["now"])
    monkeypatch.setattr(Config, "PRESENCE_ROTATION", ["games"])

    pres = PresenceCog(bot)
    await pres.presence_task.coro(pres)
    assert "Dota2" in bot.presence_history[-1].name

    await db.games.add_game_minutes(alice.id, guild.id, "WoW", 500.0)
    mono["now"] = 1005.0  # Well inside 600s TTL; must invalidate via games epoch bump.
    await pres.presence_task.coro(pres)
    assert "WoW" in bot.presence_history[-1].name
