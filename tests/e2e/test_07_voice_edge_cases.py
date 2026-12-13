"""E2E Scenarios 48-54: Voice Channel Switching, Moderation Tiers, Midnight Boundary, and Voice Recovery."""

import datetime
from types import SimpleNamespace

import discord

from tests.e2e.fakes import FakeVoiceState, move_member_voice


def _playing(name: str):
    return SimpleNamespace(type=discord.ActivityType.playing, name=name)


async def test_scenario_48_voice_channel_switch_preserves_prior_overlap(e2e_env, monkeypatch):
    bot, guild, db, refs = e2e_env
    alice = guild.add_member(111, "alice")
    bob = guild.add_member(222, "bob")

    t0 = datetime.datetime(2026, 12, 13, 10, 0, tzinfo=datetime.timezone.utc)
    now_ref = {"t": t0}
    monkeypatch.setattr("iris.services.voice_tracker.utc_now", lambda: now_ref["t"])

    b1, a1 = move_member_voice(alice, refs["voice1"])
    await bot.voice_tracker.handle_voice_state_update(alice, b1, a1)
    b2, a2 = move_member_voice(bob, refs["voice1"])
    await bot.voice_tracker.handle_voice_state_update(bob, b2, a2)

    now_ref["t"] = t0 + datetime.timedelta(minutes=10)
    b_sw, a_sw = move_member_voice(alice, refs["voice2"])
    await bot.voice_tracker.handle_voice_state_update(alice, b_sw, a_sw)

    # New session in voice2 is unqualified because voice2 has no peers.
    sess = bot.voice_tracker.active_sessions[(guild.id, alice.id)]
    assert sess.is_qualified is False

    # Prior 10m overlap with Bob in voice1 was persisted cleanly.
    partners = (await db.activity.get_user_profile_bundle(alice.id, guild.id))["partners"]
    assert len(partners) == 1 and partners[0]["partner_id"] == bob.id
    assert abs(partners[0]["overlap"] - 10.0) < 0.1


async def test_scenario_49_bot_or_linked_alt_alone_in_voice_is_not_qualified_human_peer(e2e_env, monkeypatch):
    bot, guild, db, refs = e2e_env
    alice = guild.add_member(111, "alice")
    other_bot = guild.add_member(888, "music_bot", bot=True)

    t0 = datetime.datetime(2026, 12, 13, 11, 0, tzinfo=datetime.timezone.utc)
    now_ref = {"t": t0}
    monkeypatch.setattr("iris.services.voice_tracker.utc_now", lambda: now_ref["t"])

    refs["voice1"].voice_members.append(other_bot)
    b, a = move_member_voice(alice, refs["voice1"])
    await bot.voice_tracker.handle_voice_state_update(alice, b, a)

    assert bot.voice_tracker.active_sessions[(guild.id, alice.id)].is_qualified is False

    now_ref["t"] = t0 + datetime.timedelta(minutes=15)
    b, a = move_member_voice(alice, None)
    await bot.voice_tracker.handle_voice_state_update(alice, b, a)

    row = await db.activity.get_user_data(alice.id, guild.id)
    assert abs(row["voice_minutes"] - 15.0) < 0.05
    assert row["qualified_voice_minutes"] == 0.0


async def test_scenario_50_stream_captures_playing_game_name_detail(e2e_env, monkeypatch):
    bot, guild, db, refs = e2e_env
    alice = guild.add_member(111, "alice")
    bob = guild.add_member(222, "bob")
    alice.activities = [_playing("World of Warcraft")]

    t0 = datetime.datetime(2026, 12, 13, 12, 0, tzinfo=datetime.timezone.utc)
    now_ref = {"t": t0}
    monkeypatch.setattr("iris.services.voice_tracker.utc_now", lambda: now_ref["t"])

    move_member_voice(bob, refs["voice1"])
    b, a = move_member_voice(alice, refs["voice1"], self_stream=True)
    await bot.voice_tracker.handle_voice_state_update(alice, b, a)

    now_ref["t"] = t0 + datetime.timedelta(minutes=6)
    b, a = move_member_voice(alice, None)
    await bot.voice_tracker.handle_voice_state_update(alice, b, a)

    streams = await db.voice.get_stream_history(guild.id, days=7)
    assert len(streams) == 1
    assert "World of Warcraft" in streams[0]["stream_detail"]


async def test_scenario_51_midnight_utc_boundary_voice_session_persists_cleanly(e2e_env, monkeypatch):
    bot, guild, db, refs = e2e_env
    alice = guild.add_member(111, "alice")
    bob = guild.add_member(222, "bob")

    t_join = datetime.datetime(2026, 12, 13, 23, 55, tzinfo=datetime.timezone.utc)
    t_leave = datetime.datetime(2026, 12, 14, 0, 10, tzinfo=datetime.timezone.utc)
    now_ref = {"t": t_join}
    monkeypatch.setattr("iris.services.voice_tracker.utc_now", lambda: now_ref["t"])

    b_bob, a_bob = move_member_voice(bob, refs["voice1"])
    await bot.voice_tracker.handle_voice_state_update(bob, b_bob, a_bob)
    b, a = move_member_voice(alice, refs["voice1"])
    await bot.voice_tracker.handle_voice_state_update(alice, b, a)

    now_ref["t"] = t_leave
    b, a = move_member_voice(alice, None)
    await bot.voice_tracker.handle_voice_state_update(alice, b, a)

    async with db.pool.acquire() as conn:
        vs = await conn.fetchrow("SELECT start_time, end_time, duration_minutes FROM voice_sessions WHERE user_id = $1", alice.id)
    assert vs["start_time"] < vs["end_time"]
    assert abs(vs["duration_minutes"] - 15.0) < 0.05


async def test_scenario_52_moderator_server_mute_and_deafen_adjust_tiers(e2e_env, monkeypatch):
    bot, guild, db, refs = e2e_env
    alice = guild.add_member(111, "alice")
    bob = guild.add_member(222, "bob")

    t0 = datetime.datetime(2026, 12, 13, 14, 0, tzinfo=datetime.timezone.utc)
    now_ref = {"t": t0}
    monkeypatch.setattr("iris.services.voice_tracker.utc_now", lambda: now_ref["t"])

    move_member_voice(bob, refs["voice1"])
    # Server mute (mute=True, self_mute=False) -> tier 1.
    before = FakeVoiceState(channel=None)
    after = FakeVoiceState(channel=refs["voice1"], mute=True)
    refs["voice1"].voice_members.append(alice)
    alice.voice = after
    await bot.voice_tracker.handle_voice_state_update(alice, before, after)

    assert bot.voice_tracker.active_sessions[(guild.id, alice.id)].multiplier == 1

    # Server deafen (deaf=True, self_deaf=False) -> tier 0 -> closes session.
    now_ref["t"] = t0 + datetime.timedelta(minutes=5)
    before2 = after
    after2 = FakeVoiceState(channel=refs["voice1"], mute=True, deaf=True)
    alice.voice = after2
    await bot.voice_tracker.handle_voice_state_update(alice, before2, after2)

    assert (guild.id, alice.id) not in bot.voice_tracker.active_sessions
    row = await db.activity.get_user_data(alice.id, guild.id)
    assert abs(row["points_total"] - 5.0) < 0.05


async def test_scenario_53_repeat_same_day_voice_overlap_accumulates_sum(e2e_env, monkeypatch):
    bot, guild, db, refs = e2e_env
    alice = guild.add_member(111, "alice")
    bob = guild.add_member(222, "bob")

    t0 = datetime.datetime(2026, 12, 13, 10, 0, tzinfo=datetime.timezone.utc)
    now_ref = {"t": t0}
    monkeypatch.setattr("iris.services.voice_tracker.utc_now", lambda: now_ref["t"])

    b_bob, a_bob = move_member_voice(bob, refs["voice1"])
    await bot.voice_tracker.handle_voice_state_update(bob, b_bob, a_bob)
    b, a = move_member_voice(alice, refs["voice1"])
    await bot.voice_tracker.handle_voice_state_update(alice, b, a)
    now_ref["t"] = t0 + datetime.timedelta(minutes=10)
    b, a = move_member_voice(alice, None)
    await bot.voice_tracker.handle_voice_state_update(alice, b, a)

    # Rejoin later the same day for 15 more overlapping minutes -> total 25.0.
    now_ref["t"] = t0 + datetime.timedelta(hours=2)
    b, a = move_member_voice(alice, refs["voice1"])
    await bot.voice_tracker.handle_voice_state_update(alice, b, a)
    now_ref["t"] = t0 + datetime.timedelta(hours=2, minutes=15)
    b, a = move_member_voice(alice, None)
    await bot.voice_tracker.handle_voice_state_update(alice, b, a)

    partners = (await db.activity.get_user_profile_bundle(alice.id, guild.id))["partners"]
    assert abs(partners[0]["overlap"] - 25.0) < 0.1


async def test_scenario_54_stage_1_member_joining_voice_transitions_without_chatting(e2e_env):
    bot, guild, db, refs = e2e_env
    charlie = guild.add_member(112, "charlie", roles=[guild.default_role, refs["r_s1"]])

    b, a = move_member_voice(charlie, refs["voice1"])
    await bot.voice_tracker.handle_voice_state_update(charlie, b, a)

    assert refs["r_s1"] not in charlie.roles
    assert refs["r_s2"] in charlie.roles
    row = await db.activity.get_user_data(charlie.id, guild.id)
    assert row["returned_at"] is not None
