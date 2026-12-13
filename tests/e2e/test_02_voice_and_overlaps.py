"""E2E Scenarios 06-12: Voice Sessions, Tiers, Multi-Account Voice, and Peer Overlaps."""

import datetime

from iris.config import Config
from iris.discord.cogs.events import EventsCog
from tests.e2e.fakes import move_member_voice


async def test_scenario_06_solo_voice_transitions_to_qualified_when_peer_joins(e2e_env, monkeypatch):
    bot, guild, db, refs = e2e_env
    alice = guild.add_member(111, "alice")
    bob = guild.add_member(222, "bob")

    t0 = datetime.datetime(2026, 12, 13, 10, 0, tzinfo=datetime.timezone.utc)
    t1 = t0 + datetime.timedelta(minutes=5)
    t2 = t0 + datetime.timedelta(minutes=11)

    now_ref = {"t": t0}
    monkeypatch.setattr("iris.services.voice_tracker.utc_now", lambda: now_ref["t"])

    b, a = move_member_voice(alice, refs["voice1"])
    await bot.voice_tracker.handle_voice_state_update(alice, b, a)
    assert bot.voice_tracker.active_sessions[(guild.id, alice.id)].is_qualified is False

    now_ref["t"] = t1
    b2, a2 = move_member_voice(bob, refs["voice1"])
    await bot.voice_tracker.handle_voice_state_update(bob, b2, a2)

    assert bot.voice_tracker.active_sessions[(guild.id, alice.id)].is_qualified is True
    assert bot.voice_tracker.active_sessions[(guild.id, bob.id)].is_qualified is True

    now_ref["t"] = t2
    b, a = move_member_voice(alice, None)
    await bot.voice_tracker.handle_voice_state_update(alice, b, a)

    alice_data = await db.activity.get_user_data(alice.id, guild.id)
    assert abs(alice_data["voice_minutes"] - 11.0) < 0.05
    assert abs(alice_data["qualified_voice_minutes"] - 6.0) < 0.05


async def test_scenario_07_main_and_alt_share_best_tier_session(e2e_env, monkeypatch):
    bot, guild, db, refs = e2e_env
    main_bob = guild.add_member(100, "main_bob")
    alt_bob = guild.add_member(200, "alt_bob")
    charlie = guild.add_member(300, "charlie")
    monkeypatch.setattr(Config, "USER_MAPPING", {alt_bob.id: main_bob.id})

    t0 = datetime.datetime(2026, 12, 13, 12, 0, tzinfo=datetime.timezone.utc)
    t1 = t0 + datetime.timedelta(minutes=8)
    now_ref = {"t": t0}
    monkeypatch.setattr("iris.services.voice_tracker.utc_now", lambda: now_ref["t"])

    move_member_voice(charlie, refs["voice2"])

    b1, a1 = move_member_voice(main_bob, refs["voice1"], self_deaf=True)
    await bot.voice_tracker.handle_voice_state_update(main_bob, b1, a1)
    assert (guild.id, main_bob.id) not in bot.voice_tracker.active_sessions

    b2, a2 = move_member_voice(alt_bob, refs["voice2"], self_stream=True)
    await bot.voice_tracker.handle_voice_state_update(alt_bob, b2, a2)

    sess = bot.voice_tracker.active_sessions[(guild.id, main_bob.id)]
    assert sess.is_streaming is True
    assert sess.multiplier == 2 + Config.POINTS_STREAM_BONUS

    now_ref["t"] = t1
    b2_end, a2_end = move_member_voice(alt_bob, None)
    await bot.voice_tracker.handle_voice_state_update(alt_bob, b2_end, a2_end)

    assert (guild.id, main_bob.id) not in bot.voice_tracker.active_sessions
    main_data = await db.activity.get_user_data(main_bob.id, guild.id)
    assert abs(main_data["stream_minutes"] - 8.0) < 0.05


async def test_scenario_08_moving_to_afk_stops_accumulation(e2e_env, monkeypatch):
    bot, guild, db, refs = e2e_env
    alice = guild.add_member(111, "alice")

    t0 = datetime.datetime(2026, 12, 13, 14, 0, tzinfo=datetime.timezone.utc)
    t1 = t0 + datetime.timedelta(minutes=12)
    t2 = t1 + datetime.timedelta(minutes=30)
    now_ref = {"t": t0}
    monkeypatch.setattr("iris.services.voice_tracker.utc_now", lambda: now_ref["t"])

    b, a = move_member_voice(alice, refs["voice1"])
    await bot.voice_tracker.handle_voice_state_update(alice, b, a)

    now_ref["t"] = t1
    b, a = move_member_voice(alice, refs["afk"])
    await bot.voice_tracker.handle_voice_state_update(alice, b, a)
    assert (guild.id, alice.id) not in bot.voice_tracker.active_sessions

    now_ref["t"] = t2
    b, a = move_member_voice(alice, None)
    await bot.voice_tracker.handle_voice_state_update(alice, b, a)

    row = await db.activity.get_user_data(alice.id, guild.id)
    assert abs(row["voice_minutes"] - 12.0) < 0.05


async def test_scenario_09_mid_session_toggles_split_weighted_slices(e2e_env, monkeypatch):
    bot, guild, db, refs = e2e_env
    alice = guild.add_member(111, "alice")
    bob = guild.add_member(222, "bob")

    t0 = datetime.datetime(2026, 12, 13, 15, 0, tzinfo=datetime.timezone.utc)
    now_ref = {"t": t0}
    monkeypatch.setattr("iris.services.voice_tracker.utc_now", lambda: now_ref["t"])

    # Bob already present, Alice joins unmuted (4 mins, tier 2)
    move_member_voice(bob, refs["voice1"])
    b, a = move_member_voice(alice, refs["voice1"])
    await bot.voice_tracker.handle_voice_state_update(alice, b, a)

    # Alice turns on stream (6 mins, tier 2 + stream_bonus)
    now_ref["t"] = t0 + datetime.timedelta(minutes=4)
    b, a = move_member_voice(alice, refs["voice1"], self_stream=True)
    await bot.voice_tracker.handle_voice_state_update(alice, b, a)

    # Alice deafens (tier 0 -> ends session)
    now_ref["t"] = t0 + datetime.timedelta(minutes=10)
    b, a = move_member_voice(alice, refs["voice1"], self_deaf=True)
    await bot.voice_tracker.handle_voice_state_update(alice, b, a)

    async with db.pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT duration_minutes, is_streaming FROM voice_sessions WHERE user_id = $1 ORDER BY start_time ASC",
            alice.id,
        )
    assert len(rows) == 2
    assert abs(rows[0]["duration_minutes"] - 4.0) < 0.05 and not bool(rows[0]["is_streaming"])
    assert abs(rows[1]["duration_minutes"] - 6.0) < 0.05 and bool(rows[1]["is_streaming"])

    row = await db.activity.get_user_data(alice.id, guild.id)
    expected_pts = 4 * 2 + 6 * (2 + Config.POINTS_STREAM_BONUS)
    assert abs(row["points_total"] - expected_pts) < 0.1


async def test_scenario_10_staggered_peers_record_bidirectional_overlaps(e2e_env, monkeypatch):
    bot, guild, db, refs = e2e_env
    alice = guild.add_member(111, "alice")
    bob = guild.add_member(222, "bob")

    t0 = datetime.datetime(2026, 12, 13, 10, 0, tzinfo=datetime.timezone.utc)
    now_ref = {"t": t0}
    monkeypatch.setattr("iris.services.voice_tracker.utc_now", lambda: now_ref["t"])

    b, a = move_member_voice(alice, refs["voice1"])
    await bot.voice_tracker.handle_voice_state_update(alice, b, a)

    now_ref["t"] = t0 + datetime.timedelta(minutes=10)
    b, a = move_member_voice(bob, refs["voice1"])
    await bot.voice_tracker.handle_voice_state_update(bob, b, a)

    now_ref["t"] = t0 + datetime.timedelta(minutes=30)
    b, a = move_member_voice(alice, None)
    await bot.voice_tracker.handle_voice_state_update(alice, b, a)

    alice_partners = (await db.activity.get_user_profile_bundle(alice.id, guild.id))["partners"]
    bob_partners = (await db.activity.get_user_profile_bundle(bob.id, guild.id))["partners"]
    assert len(alice_partners) == 1 and alice_partners[0]["partner_id"] == bob.id
    assert abs(alice_partners[0]["overlap"] - 20.0) < 0.1
    assert len(bob_partners) == 1 and bob_partners[0]["partner_id"] == alice.id
    assert abs(bob_partners[0]["overlap"] - 20.0) < 0.1


async def test_scenario_11_qualified_voice_awards_basic_member_and_skips_repeat_db(e2e_env, monkeypatch):
    bot, guild, db, refs = e2e_env
    alice = guild.add_member(111, "alice")
    bob = guild.add_member(222, "bob")
    alt_alice = guild.add_member(333, "alt_alice", roles=[guild.default_role, refs["r_exempt"]])
    monkeypatch.setattr(Config, "USER_MAPPING", {alt_alice.id: alice.id})

    t0 = datetime.datetime(2026, 12, 13, 18, 0, tzinfo=datetime.timezone.utc)
    now_ref = {"t": t0}
    monkeypatch.setattr("iris.services.voice_tracker.utc_now", lambda: now_ref["t"])

    move_member_voice(bob, refs["voice1"])
    b, a = move_member_voice(alice, refs["voice1"])
    await bot.voice_tracker.handle_voice_state_update(alice, b, a)

    now_ref["t"] = t0 + datetime.timedelta(minutes=16)
    b, a = move_member_voice(alice, None)
    await bot.voice_tracker.handle_voice_state_update(alice, b, a)

    assert refs["r_basic"] in alice.roles
    assert refs["r_basic"] not in alt_alice.roles

    # Next award check should exit before hitting db.activity.get_user_data.
    calls = {"count": 0}
    orig = db.activity.get_user_data

    async def spy_get_user_data(*args, **kwargs):
        calls["count"] += 1
        return await orig(*args, **kwargs)

    monkeypatch.setattr(db.activity, "get_user_data", spy_get_user_data)
    await bot.inactivity.check_basic_member_award(alice)
    assert calls["count"] == 0


async def test_scenario_12_startup_recovery_reconciles_ongoing_and_stale_voice_sessions(e2e_env, monkeypatch):
    bot, guild, db, refs = e2e_env
    alice = guild.add_member(111, "alice")
    bob = guild.add_member(222, "bob")

    pre_boot = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(minutes=20)
    await db.voice.start_voice_session(alice.id, guild.id, refs["voice1"].id, pre_boot, 2.0, False, "Voice")
    await db.voice.start_voice_session(bob.id, guild.id, refs["voice1"].id, pre_boot, 2.0, False, "Voice")

    # Alice is still in voice at startup; Bob disconnected while bot was down.
    move_member_voice(alice, refs["voice1"])
    cog = EventsCog(bot)
    await cog.on_ready()

    assert (guild.id, alice.id) in bot.voice_tracker.active_sessions
    assert (guild.id, bob.id) not in bot.voice_tracker.active_sessions
    db_active = await db.voice.get_active_voice_sessions()
    assert (guild.id, alice.id) in db_active
    assert (guild.id, bob.id) not in db_active

    bob_stats = await db.activity.get_user_data(bob.id, guild.id)
    assert bob_stats is not None and bob_stats["voice_minutes"] >= 19.5

