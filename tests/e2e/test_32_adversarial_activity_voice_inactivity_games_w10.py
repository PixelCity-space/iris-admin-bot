"""Wave 10 Adversarial E2E Scenarios (01 - 18): Activity, Voice, Inactivity & Games."""

import datetime
from types import SimpleNamespace

import discord
import pytest

from iris.config import Config
from iris.discord.cogs.events import EventsCog
from iris.discord.cogs.presence import PresenceCog
from iris.services.elites import ElitesService
from iris.services.game_tracker import GameTracker
from tests.e2e.fakes import FakeMessage, move_member_voice


def _patch_clock(monkeypatch, now_dt: datetime.datetime) -> None:
    today = now_dt.date()
    for mod in (
        "iris.utils",
        "iris.db.repositories.activity",
        "iris.db.repositories.analytics",
        "iris.db.repositories.elites",
        "iris.db.repositories.games",
        "iris.db.repositories.stats",
        "iris.db.repositories.voice",
        "iris.services.activity",
        "iris.services.voice_tracker",
        "iris.services.inactivity",
        "iris.services.game_tracker",
        "iris.services.elites",
        "iris.discord.cogs.elites",
        "iris.discord.cogs.events",
    ):
        monkeypatch.setattr(f"{mod}.utc_now", lambda _d=now_dt: _d, raising=False)
        monkeypatch.setattr(f"{mod}.utc_today", lambda _t=today: _t, raising=False)


def _act(atype: discord.ActivityType, name: str):
    return SimpleNamespace(type=atype, name=name)


def _spotify(title: str):
    return SimpleNamespace(type=discord.ActivityType.listening, name="Spotify", title=title)


def _move_stage_voice(member, channel, *, suppress: bool = False, self_mute: bool = False):
    before, after = move_member_voice(member, channel, self_mute=self_mute)
    if channel is not None:
        after.suppress = suppress
        member.voice = after
    return before, after


# ---------------------------------------------------------------------------
# Feature 1: Chat activity scoring, anti-spam, and special message payloads (01 - 05)
# ---------------------------------------------------------------------------


async def test_w10_01_forwarded_message_snapshots_scores_and_wakes_stage1(e2e_env):
    bot, guild, db, refs = e2e_env
    alice = guild.add_member(111, "alice", roles=[guild.default_role, refs["r_s1"]])

    msg = FakeMessage(2001, refs["general"], alice, content="")
    msg.message_snapshots = [
        SimpleNamespace(
            content="Check out this forwarded announcement with full details!",
            attachments=[],
            embeds=[],
        )
    ]

    cog = EventsCog(bot)
    await cog.on_message(msg)
    await bot.activity_tracker.buffer.flush()

    data = await db.activity.get_user_data(alice.id, guild.id)
    assert data is not None and data["points_total"] > 0, (
        "Forwarded message payload in message_snapshots earned 0 points"
    )
    assert refs["r_s2"] in alice.roles and refs["r_s1"] not in alice.roles, (
        "Forwarded message failed to transition Stage 1 member to Stage 2"
    )


async def test_w10_02_repeated_identical_media_url_blocked_by_duplicate_filter(e2e_env, monkeypatch):
    bot, guild, db, refs = e2e_env
    bob = guild.add_member(222, "bob")
    t0 = datetime.datetime(2026, 4, 20, 12, 0, 0, tzinfo=datetime.UTC)
    _patch_clock(monkeypatch, t0)

    cog = EventsCog(bot)
    for idx in range(5):
        _patch_clock(monkeypatch, t0 + datetime.timedelta(seconds=idx * 2))
        await cog.on_message(
            FakeMessage(2100 + idx, refs["general"], bob, content="https://tenor.com/view/dance-123")
        )
    await bot.activity_tracker.buffer.flush()

    data = await db.activity.get_user_data(bob.id, guild.id)
    assert data is not None
    expected_once = Config.POINTS_MESSAGE_BASE + Config.POINTS_MEDIA_BONUS
    assert (
        data["message_count"] == 1
        and data["media_count"] == 1
        and data["points_total"] == pytest.approx(expected_once)
    ), (
        f"Identical media URL spam bypassed duplicate filter: message_count={data['message_count']}, "
        f"media_count={data['media_count']}, points_total={data['points_total']}"
    )


async def test_w10_03_buffered_stage1_return_not_reverted_by_inactivity_sweep(e2e_env, monkeypatch):
    bot, guild, db, refs = e2e_env
    t_now = datetime.datetime(2026, 4, 20, 12, 0, 0, tzinfo=datetime.UTC)
    _patch_clock(monkeypatch, t_now)
    alice = guild.add_member(111, "alice", roles=[guild.default_role, refs["r_s1"]])

    stale_ts = t_now - datetime.timedelta(days=15)
    async with db.pool.acquire() as conn:
        await conn.execute(
            "INSERT INTO user_activity (user_id, guild_id, message_count, points_total, last_active, returned_at) "
            "VALUES ($1, $2, 10, 50.0, $3, NULL)",
            alice.id,
            guild.id,
            stale_ts,
        )

    bot.activity_tracker.buffer.enabled = True
    cog = EventsCog(bot)
    await cog.on_message(FakeMessage(2201, refs["general"], alice, content="I'm back!"))
    assert refs["r_s2"] in alice.roles and refs["r_s1"] not in alice.roles

    # Scheduled inactivity sweep fires before the 2s activity buffer flushes
    await bot.inactivity.run_inactivity_check([guild])
    await bot.activity_tracker.buffer.flush()

    assert refs["r_s2"] in alice.roles and refs["r_s1"] not in alice.roles, (
        "Inactivity sweep reverted returning Stage 1 member back to Stage 1 because activity was still buffered"
    )
    row = await db.activity.get_user_data(alice.id, guild.id)
    assert row is not None and row["returned_at"] is not None


async def test_w10_04_first_time_stage1_return_without_db_row_clears_stage2_under_buffer(e2e_env, monkeypatch):
    bot, guild, db, refs = e2e_env
    t0 = datetime.datetime(2026, 4, 20, 12, 0, 0, tzinfo=datetime.UTC)
    _patch_clock(monkeypatch, t0)
    alice = guild.add_member(111, "alice", roles=[guild.default_role, refs["r_s1"]])

    # No pre-existing user_activity row; buffering is active
    bot.activity_tracker.buffer.enabled = True
    cog = EventsCog(bot)
    await cog.on_message(FakeMessage(2301, refs["general"], alice, content="First message after hiatus"))
    assert refs["r_s2"] in alice.roles and refs["r_s1"] not in alice.roles

    await bot.activity_tracker.buffer.flush()

    _patch_clock(monkeypatch, t0 + datetime.timedelta(seconds=120))
    await cog.on_message(FakeMessage(2302, refs["general"], alice, content="Still chatting two minutes later"))
    await bot.activity_tracker.buffer.flush()

    assert refs["r_s2"] not in alice.roles, (
        "Stage 2 grace role remained stuck because returned_at UPDATE hit 0 rows before buffer insert"
    )
    row = await db.activity.get_user_data(alice.id, guild.id)
    assert row is not None and row["returned_at"] is None


async def test_w10_05_second_distinct_emoji_or_alt_reaction_on_same_message_ignored(e2e_env, monkeypatch):
    bot, guild, db, refs = e2e_env
    alice = guild.add_member(111, "alice")
    alt_alice = guild.add_member(112, "alt_alice")
    bob = guild.add_member(222, "bob")
    monkeypatch.setattr(Config, "USER_MAPPING", {alt_alice.id: alice.id})

    t0 = datetime.datetime(2026, 4, 20, 12, 0, 0, tzinfo=datetime.UTC)
    _patch_clock(monkeypatch, t0)

    post = FakeMessage(2401, refs["general"], bob, content="Good post")
    refs["general"].messages.append(post)
    bot.cached_messages.append(post)

    cog = EventsCog(bot)
    await cog.on_raw_reaction_add(
        SimpleNamespace(guild_id=guild.id, channel_id=refs["general"].id, message_id=post.id, user_id=alice.id, member=alice, emoji="🔥")
    )
    _patch_clock(monkeypatch, t0 + datetime.timedelta(seconds=25))
    await cog.on_raw_reaction_add(
        SimpleNamespace(guild_id=guild.id, channel_id=refs["general"].id, message_id=post.id, user_id=alice.id, member=alice, emoji="❤️")
    )
    _patch_clock(monkeypatch, t0 + datetime.timedelta(seconds=50))
    await cog.on_raw_reaction_add(
        SimpleNamespace(guild_id=guild.id, channel_id=refs["general"].id, message_id=post.id, user_id=alt_alice.id, member=alt_alice, emoji="👍")
    )
    await bot.activity_tracker.buffer.flush()

    data = await db.activity.get_user_data(alice.id, guild.id)
    assert data is not None and data["points_total"] == pytest.approx(Config.POINTS_REACTION)
    async with db.pool.acquire() as conn:
        cnt = await conn.fetchval(
            "SELECT COUNT(*) FROM reaction_history WHERE user_id = $1 AND guild_id = $2",
            alice.id,
            guild.id,
        )
    assert cnt == 1


# ---------------------------------------------------------------------------
# Feature 2: Voice qualification, multi-account voice, and Stage channels (06 - 10)
# ---------------------------------------------------------------------------


async def test_w10_06_muted_or_disconnecting_alt_keeps_main_voice_qualification(e2e_env, monkeypatch):
    bot, guild, db, refs = e2e_env
    main_bob = guild.add_member(101, "main_bob")
    alt_bob = guild.add_member(202, "alt_bob")
    charlie = guild.add_member(303, "charlie")
    monkeypatch.setattr(Config, "USER_MAPPING", {alt_bob.id: main_bob.id})

    t0 = datetime.datetime(2026, 4, 20, 12, 0, 0, tzinfo=datetime.UTC)
    _patch_clock(monkeypatch, t0)
    cog = EventsCog(bot)

    b, a = move_member_voice(charlie, refs["voice1"])
    await cog.on_voice_state_update(charlie, b, a)
    b, a = move_member_voice(main_bob, refs["voice1"], self_mute=False)
    await cog.on_voice_state_update(main_bob, b, a)

    _patch_clock(monkeypatch, t0 + datetime.timedelta(minutes=2))
    b, a = move_member_voice(alt_bob, refs["voice2"], self_mute=True)
    await cog.on_voice_state_update(alt_bob, b, a)

    _patch_clock(monkeypatch, t0 + datetime.timedelta(minutes=10))
    b, a = move_member_voice(alt_bob, None)
    await cog.on_voice_state_update(alt_bob, b, a)

    _patch_clock(monkeypatch, t0 + datetime.timedelta(minutes=20))
    b, a = move_member_voice(main_bob, None)
    await cog.on_voice_state_update(main_bob, b, a)

    data = await db.activity.get_user_data(main_bob.id, guild.id)
    assert data is not None
    assert data["qualified_voice_minutes"] == pytest.approx(20.0, abs=0.1), (
        f"Muted/disconnecting alt revoked Main's qualified_voice_minutes: {data['qualified_voice_minutes']}"
    )
    assert refs["r_basic"] in main_bob.roles


async def test_w10_07_main_leaving_voice1_while_alt_streams_voice2_records_voice1_overlap(e2e_env, monkeypatch):
    bot, guild, db, refs = e2e_env
    main_bob = guild.add_member(101, "main_bob")
    alt_bob = guild.add_member(202, "alt_bob")
    alice = guild.add_member(301, "alice")
    charlie = guild.add_member(302, "charlie")
    monkeypatch.setattr(Config, "USER_MAPPING", {alt_bob.id: main_bob.id})

    t0 = datetime.datetime(2026, 4, 20, 12, 0, 0, tzinfo=datetime.UTC)
    _patch_clock(monkeypatch, t0)
    cog = EventsCog(bot)

    for member, ch, stream in (
        (alice, refs["voice1"], False),
        (charlie, refs["voice2"], False),
        (main_bob, refs["voice1"], False),
        (alt_bob, refs["voice2"], True),
    ):
        b, a = move_member_voice(member, ch, self_stream=stream)
        await cog.on_voice_state_update(member, b, a)

    _patch_clock(monkeypatch, t0 + datetime.timedelta(minutes=10))
    b, a = move_member_voice(main_bob, None)
    await cog.on_voice_state_update(main_bob, b, a)

    _patch_clock(monkeypatch, t0 + datetime.timedelta(minutes=20))
    b, a = move_member_voice(alt_bob, None)
    await cog.on_voice_state_update(alt_bob, b, a)

    async with db.pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT user_id1 AS user_id, user_id2 AS partner_id, SUM(overlap_minutes) AS mins "
            "FROM voice_overlaps WHERE guild_id = $1 AND user_id1 = $2 GROUP BY user_id1, user_id2",
            guild.id,
            main_bob.id,
        )
    by_partner = {r["partner_id"]: float(r["mins"]) for r in rows}
    assert by_partner.get(alice.id, 0.0) == pytest.approx(10.0, abs=0.1), (
        f"Main leaving Voice-1 while Alt streamed in Voice-2 lost Voice-1 overlap with Alice: {by_partner}"
    )
    assert by_partner.get(charlie.id, 0.0) == pytest.approx(20.0, abs=0.1)


async def test_w10_08_stage_channel_suppressed_pairs_and_speaker_promotion(e2e_env, monkeypatch):
    bot, guild, db, refs = e2e_env
    stage = guild.add_channel(2004, "TownHall", channel_type=discord.ChannelType.stage_voice)
    alice = guild.add_member(111, "alice")
    bob = guild.add_member(222, "bob")

    t0 = datetime.datetime(2026, 4, 20, 14, 0, 0, tzinfo=datetime.UTC)
    _patch_clock(monkeypatch, t0)
    cog = EventsCog(bot)

    b, a = _move_stage_voice(alice, stage, suppress=True)
    await cog.on_voice_state_update(alice, b, a)
    b, a = _move_stage_voice(bob, stage, suppress=True)
    await cog.on_voice_state_update(bob, b, a)

    _patch_clock(monkeypatch, t0 + datetime.timedelta(minutes=10))
    b, a = _move_stage_voice(alice, stage, suppress=False)
    await cog.on_voice_state_update(alice, b, a)

    _patch_clock(monkeypatch, t0 + datetime.timedelta(minutes=30))
    b, a = _move_stage_voice(alice, None)
    await cog.on_voice_state_update(alice, b, a)
    b, a = _move_stage_voice(bob, None)
    await cog.on_voice_state_update(bob, b, a)

    alice_data = await db.activity.get_user_data(alice.id, guild.id)
    bob_data = await db.activity.get_user_data(bob.id, guild.id)
    assert alice_data is not None and alice_data["qualified_voice_minutes"] == pytest.approx(20.0, abs=0.1)
    assert refs["r_basic"] in alice.roles
    assert refs["r_basic"] not in bob.roles
    # Two suppressed audience listeners with no active speaker should earn 0 peer voice points
    assert (bob_data or {}).get("points_total", 0.0) == pytest.approx(0.0) or (
        bob_data is not None and bob_data["points_total"] < 20.0
    ), f"Suppressed audience pair earned peer voice points without a speaker: {bob_data}"
    assert (alice_data["points_total"] - 40.0) == pytest.approx(0.0, abs=0.5), (
        f"Suppressed 10m slice awarded points to Alice: total_points={alice_data['points_total']}"
    )


async def test_w10_09_self_deafened_during_downtime_earns_zero_post_reboot_voice_minutes(e2e_env, monkeypatch):
    bot, guild, db, refs = e2e_env
    alice = guild.add_member(111, "alice")
    bob = guild.add_member(222, "bob")

    t0 = datetime.datetime(2026, 4, 20, 12, 0, 0, tzinfo=datetime.UTC)
    _patch_clock(monkeypatch, t0)
    cog = EventsCog(bot)

    b, a = move_member_voice(bob, refs["voice1"])
    await cog.on_voice_state_update(bob, b, a)
    b, a = move_member_voice(alice, refs["voice1"])
    await cog.on_voice_state_update(alice, b, a)

    # Simulate bot restart: Alice self-deafened during downtime before bot reconnected
    bot.voice_tracker.active_sessions.clear()
    move_member_voice(alice, refs["voice1"], self_deaf=True)

    _patch_clock(monkeypatch, t0 + datetime.timedelta(minutes=10))
    await cog.on_ready()

    _patch_clock(monkeypatch, t0 + datetime.timedelta(minutes=40))
    b, a = move_member_voice(alice, None)
    await cog.on_voice_state_update(alice, b, a)

    data = await db.activity.get_user_data(alice.id, guild.id)
    assert data is not None
    assert data["voice_minutes"] == pytest.approx(10.0, abs=0.1), (
        f"Self-deafened member received phantom post-reboot voice minutes: {data['voice_minutes']}"
    )


async def test_w10_10_sunday_to_monday_midnight_stream_splits_prior_week_elites(e2e_env, monkeypatch):
    bot, guild, db, refs = e2e_env
    alice = guild.add_member(111, "alice")
    bob = guild.add_member(222, "bob")
    r_streamer = guild.add_role(3101, "StreamMaster", position=2)
    monkeypatch.setattr(Config, "ELITE_ROLES", {
        "spotify": {"role_id": 0, "name": "SpotiViber", "enabled": False},
        "godgamer": {"role_id": 0, "name": "GodGamer", "enabled": False},
        "variety": {"role_id": 0, "name": "VarietyGamer", "enabled": False},
        "streamer": {"role_id": r_streamer.id, "name": "StreamMaster", "enabled": True},
        "media": {"role_id": 0, "name": "MemeLord", "enabled": False},
        "hall_of_fame": {"role_id": 0, "name": "GOAT", "enabled": False},
    })

    sun_2300 = datetime.datetime(2026, 4, 19, 23, 0, 0, tzinfo=datetime.UTC)
    _patch_clock(monkeypatch, sun_2300)
    cog = EventsCog(bot)
    b, a = move_member_voice(bob, refs["voice1"])
    await cog.on_voice_state_update(bob, b, a)
    b, a = move_member_voice(alice, refs["voice1"], self_stream=True)
    await cog.on_voice_state_update(alice, b, a)

    mon_0030 = datetime.datetime(2026, 4, 20, 0, 30, 0, tzinfo=datetime.UTC)
    _patch_clock(monkeypatch, mon_0030)
    b, a = move_member_voice(alice, None)
    await cog.on_voice_state_update(alice, b, a)

    mon_0045 = datetime.datetime(2026, 4, 20, 0, 45, 0, tzinfo=datetime.UTC)
    _patch_clock(monkeypatch, mon_0045)
    await ElitesService(db).run_weekly_elites(guild, now=mon_0045)

    assert r_streamer in alice.roles, (
        "60 minutes streamed on Sunday 23:00-00:00 UTC were shifted to Monday, depriving Alice of prior week Streamer Elite"
    )


# ---------------------------------------------------------------------------
# Feature 3: Inactivity grace clearing and Basic Member role synchronization (11 - 13)
# ---------------------------------------------------------------------------


async def test_w10_11_stage1_member_in_two_hour_voice_call_clears_stage2_without_chatting(e2e_env, monkeypatch):
    bot, guild, db, refs = e2e_env
    alice = guild.add_member(111, "alice", roles=[guild.default_role, refs["r_s1"]])
    bob = guild.add_member(222, "bob")

    t0 = datetime.datetime(2026, 4, 20, 12, 0, 0, tzinfo=datetime.UTC)
    _patch_clock(monkeypatch, t0)
    cog = EventsCog(bot)

    b, a = move_member_voice(bob, refs["voice1"])
    await cog.on_voice_state_update(bob, b, a)
    b, a = move_member_voice(alice, refs["voice1"])
    await cog.on_voice_state_update(alice, b, a)
    assert refs["r_s2"] in alice.roles and refs["r_s1"] not in alice.roles

    _patch_clock(monkeypatch, t0 + datetime.timedelta(minutes=30))
    b, a = move_member_voice(alice, refs["voice1"], self_mute=True)
    await cog.on_voice_state_update(alice, b, a)

    _patch_clock(monkeypatch, t0 + datetime.timedelta(minutes=60))
    b, a = move_member_voice(alice, refs["voice2"])
    await cog.on_voice_state_update(alice, b, a)

    _patch_clock(monkeypatch, t0 + datetime.timedelta(minutes=120))
    b, a = move_member_voice(alice, None)
    await cog.on_voice_state_update(alice, b, a)

    assert refs["r_s2"] not in alice.roles, (
        "Stage 2 grace role was never cleared during a continuous 2-hour voice call"
    )
    row = await db.activity.get_user_data(alice.id, guild.id)
    assert row is not None and row["returned_at"] is None


async def test_w10_12_newly_linked_alt_receives_basic_member_when_main_already_holds_it(e2e_env, monkeypatch):
    bot, guild, db, refs = e2e_env
    main_bob = guild.add_member(101, "main_bob", roles=[guild.default_role, refs["r_basic"]])
    alt_bob = guild.add_member(202, "alt_bob")
    alice = guild.add_member(301, "alice")
    monkeypatch.setattr(Config, "USER_MAPPING", {alt_bob.id: main_bob.id})

    t0 = datetime.datetime(2026, 4, 20, 12, 0, 0, tzinfo=datetime.UTC)
    _patch_clock(monkeypatch, t0)
    async with db.pool.acquire() as conn:
        await conn.execute(
            "INSERT INTO user_activity (user_id, guild_id, voice_minutes, qualified_voice_minutes, points_total, last_active) "
            "VALUES ($1, $2, 30.0, 30.0, 60.0, $3)",
            main_bob.id,
            guild.id,
            t0,
        )

    cog = EventsCog(bot)
    b, a = move_member_voice(alice, refs["voice1"])
    await cog.on_voice_state_update(alice, b, a)
    b, a = move_member_voice(main_bob, refs["voice1"])
    await cog.on_voice_state_update(main_bob, b, a)

    _patch_clock(monkeypatch, t0 + datetime.timedelta(minutes=5))
    b, a = move_member_voice(main_bob, None)
    await cog.on_voice_state_update(main_bob, b, a)

    assert refs["r_basic"] in alt_bob.roles, (
        "Newly linked alt did not receive Basic Member because Main already held the role"
    )


async def test_w10_13_partial_stage2_removal_failure_on_alt_preserves_returned_at_for_retry(e2e_env, monkeypatch):
    bot, guild, db, refs = e2e_env
    main_bob = guild.add_member(101, "main_bob", roles=[guild.default_role, refs["r_s2"]])
    alt_bob = guild.add_member(202, "alt_bob", roles=[guild.default_role, refs["r_s2"]])
    monkeypatch.setattr(Config, "USER_MAPPING", {alt_bob.id: main_bob.id})

    now = datetime.datetime(2026, 4, 20, 12, 0, 0, tzinfo=datetime.UTC)
    _patch_clock(monkeypatch, now)
    async with db.pool.acquire() as conn:
        await conn.execute(
            "INSERT INTO user_activity (user_id, guild_id, message_count, points_total, last_active, returned_at) "
            "VALUES ($1, $2, 5, 25.0, $3, $4)",
            main_bob.id,
            guild.id,
            now - datetime.timedelta(days=2),
            now - datetime.timedelta(days=8),
        )

    orig_remove = alt_bob.remove_roles

    async def fail_once(*roles):
        resp = SimpleNamespace(status=503, reason="Service Unavailable")
        raise discord.HTTPException(resp, "Transient 503")

    monkeypatch.setattr(alt_bob, "remove_roles", fail_once)
    await bot.inactivity.run_inactivity_check([guild])

    assert refs["r_s2"] not in main_bob.roles
    assert refs["r_s2"] in alt_bob.roles
    row_mid = await db.activity.get_user_data(main_bob.id, guild.id)
    assert row_mid is not None and row_mid["returned_at"] is not None, (
        "returned_at was prematurely cleared after Main succeeded even though Alt still holds Stage 2"
    )

    monkeypatch.setattr(alt_bob, "remove_roles", orig_remove)
    await bot.inactivity.run_inactivity_check([guild])
    assert refs["r_s2"] not in alt_bob.roles
    row_after = await db.activity.get_user_data(main_bob.id, guild.id)
    assert row_after is not None and row_after["returned_at"] is None


# ---------------------------------------------------------------------------
# Feature 4: Game presence, Spotify sessions, and bot status rotation (14 - 18)
# ---------------------------------------------------------------------------


async def test_w10_14_member_leaving_while_playing_game_and_spotify_closes_sessions(e2e_env, monkeypatch):
    bot, guild, db, refs = e2e_env
    alice = guild.add_member(111, "alice")
    r_wow = guild.add_role(3201, "WoW", position=2)

    t0 = datetime.datetime(2026, 4, 20, 12, 0, 0, tzinfo=datetime.UTC)
    _patch_clock(monkeypatch, t0)
    cog = EventsCog(bot)

    before = SimpleNamespace(id=alice.id, bot=False, guild=guild, activities=[])
    alice.activities = [_act(discord.ActivityType.playing, "World of Warcraft"), _spotify("Track A")]
    await cog.on_presence_update(before, alice)
    assert r_wow in alice.roles

    _patch_clock(monkeypatch, t0 + datetime.timedelta(minutes=10))
    guild.members.remove(alice)
    await cog.on_member_remove(alice)

    # Simulate 3 days later bot restart
    t_reboot = t0 + datetime.timedelta(days=3)
    _patch_clock(monkeypatch, t_reboot)
    bot.tracker = GameTracker(db, bot)
    await EventsCog(bot).on_ready()

    data = await db.activity.get_user_data(alice.id, guild.id)
    async with db.pool.acquire() as conn:
        games = await conn.fetch(
            "SELECT role_name, total_minutes FROM game_activity WHERE user_id = $1 AND guild_id = $2",
            alice.id,
            guild.id,
        )
    wow_mins = next((float(g["total_minutes"]) for g in games if g["role_name"] == "WoW"), 0.0)
    assert wow_mins == pytest.approx(10.0, abs=0.5), (
        f"Departed member accumulated phantom game playtime across 3 days: wow_mins={wow_mins}"
    )
    assert (data or {}).get("spotify_minutes", 0.0) == pytest.approx(10.0, abs=0.5), (
        f"Departed member accumulated phantom Spotify playtime: {(data or {}).get('spotify_minutes')}"
    )


async def test_w10_15_alt_closing_spotify_does_not_terminate_mains_concurrent_session(e2e_env, monkeypatch):
    bot, guild, db, refs = e2e_env
    main_bob = guild.add_member(101, "main_bob")
    alt_bob = guild.add_member(202, "alt_bob")
    monkeypatch.setattr(Config, "USER_MAPPING", {alt_bob.id: main_bob.id})

    t0 = datetime.datetime(2026, 4, 20, 12, 0, 0, tzinfo=datetime.UTC)
    _patch_clock(monkeypatch, t0)
    cog = EventsCog(bot)

    b_main = SimpleNamespace(id=main_bob.id, bot=False, guild=guild, activities=[])
    main_bob.activities = [_spotify("Song 1")]
    await cog.on_presence_update(b_main, main_bob)

    _patch_clock(monkeypatch, t0 + datetime.timedelta(minutes=5))
    b_alt = SimpleNamespace(id=alt_bob.id, bot=False, guild=guild, activities=[])
    alt_bob.activities = [_spotify("Song 2")]
    await cog.on_presence_update(b_alt, alt_bob)

    _patch_clock(monkeypatch, t0 + datetime.timedelta(minutes=6))
    b_alt2 = SimpleNamespace(id=alt_bob.id, bot=False, guild=guild, activities=[_spotify("Song 2")])
    alt_bob.activities = []
    await cog.on_presence_update(b_alt2, alt_bob)

    _patch_clock(monkeypatch, t0 + datetime.timedelta(minutes=60))
    b_main2 = SimpleNamespace(id=main_bob.id, bot=False, guild=guild, activities=[_spotify("Song 1")])
    main_bob.activities = []
    await cog.on_presence_update(b_main2, main_bob)

    data = await db.activity.get_user_data(main_bob.id, guild.id)
    assert data is not None
    assert data["spotify_minutes"] == pytest.approx(60.0, abs=0.1), (
        f"Alt stopping Spotify killed Main's 60m listening session early: spotify_minutes={data['spotify_minutes']}"
    )


async def test_w10_16_manual_game_role_not_stripped_after_playing_once_and_31d_inactivity(e2e_env, monkeypatch):
    bot, guild, db, refs = e2e_env
    r_wow = guild.add_role(3201, "WoW", position=2)
    bob = guild.add_member(222, "bob", roles=[guild.default_role, r_wow])

    t0 = datetime.datetime(2026, 4, 1, 12, 0, 0, tzinfo=datetime.UTC)
    _patch_clock(monkeypatch, t0)
    cog = EventsCog(bot)

    before = SimpleNamespace(id=bob.id, bot=False, guild=guild, activities=[])
    bob.activities = [_act(discord.ActivityType.playing, "World of Warcraft")]
    await cog.on_presence_update(before, bob)

    _patch_clock(monkeypatch, t0 + datetime.timedelta(minutes=5))
    before2 = SimpleNamespace(id=bob.id, bot=False, guild=guild, activities=[_act(discord.ActivityType.playing, "World of Warcraft")])
    bob.activities = []
    await cog.on_presence_update(before2, bob)

    _patch_clock(monkeypatch, t0 + datetime.timedelta(days=31))
    await bot.tracker.cleanup_inactive_roles(bot)

    assert r_wow in bob.roles, (
        "Manually assigned game role was overwritten to bot_assigned=True and stripped after 31 days"
    )


async def test_w10_17_startup_reconnect_game_sync_assigns_role_to_linked_main_and_alt(e2e_env, monkeypatch):
    bot, guild, db, refs = e2e_env
    r_wow = guild.add_role(3201, "WoW", position=2)
    main_bob = guild.add_member(101, "main_bob")
    alt_bob = guild.add_member(202, "alt_bob")
    monkeypatch.setattr(Config, "USER_MAPPING", {alt_bob.id: main_bob.id})

    alt_bob.activities = [_act(discord.ActivityType.playing, "World of Warcraft")]
    await bot.tracker.sync_guild_games_on_ready(guild, [m for m in guild.members if not m.bot])

    assert r_wow in alt_bob.roles and r_wow in main_bob.roles, (
        f"Startup game sync missed linked Main/Alt role assignment: main_roles={main_bob.roles}, alt_roles={alt_bob.roles}"
    )


async def test_w10_18_presence_elite_status_uses_server_nickname_and_refreshes_after_rollover(e2e_env, monkeypatch):
    bot, guild, db, refs = e2e_env
    bob = guild.add_member(222, "bob_global", display_name="BobNick")
    alice = guild.add_member(111, "alice_global", display_name="AliceNick")
    r_spoti = guild.add_role(3101, "SpotiViber", position=2)

    monkeypatch.setattr(Config, "ELITE_ROLES", {
        "spotify": {"role_id": r_spoti.id, "name": "SpotiViber", "enabled": True},
        "godgamer": {"role_id": 0, "name": "GodGamer", "enabled": False},
        "variety": {"role_id": 0, "name": "VarietyGamer", "enabled": False},
        "streamer": {"role_id": 0, "name": "StreamMaster", "enabled": False},
        "media": {"role_id": 0, "name": "MemeLord", "enabled": False},
        "hall_of_fame": {"role_id": 0, "name": "GOAT", "enabled": False},
    })
    monkeypatch.setattr(Config, "PRESENCE_ROTATION", ["elites"])

    # Week 1: Bob won Spotify
    mon_w1 = datetime.datetime(2026, 4, 13, 1, 0, tzinfo=datetime.UTC)
    _patch_clock(monkeypatch, mon_w1)
    await db.elites.log_elite_wins_batch([(bob.id, guild.id, "spotify", mon_w1.date())])

    presence = PresenceCog(bot)
    await presence.presence_task()
    assert "BobNick" in bot.presence_history[-1].name, (
        f"Presence status ignored server nickname 'BobNick': {bot.presence_history[-1].name}"
    )

    # Week 2: Alice logs 120m Spotify and Monday rollover runs within 600s cache TTL
    sun_w2 = datetime.datetime(2026, 4, 19, 15, 0, tzinfo=datetime.UTC)
    async with db.pool.acquire() as conn:
        await conn.execute(
            "INSERT INTO daily_stats (user_id, guild_id, date, spotify_minutes) VALUES ($1, $2, $3, 120.0)",
            alice.id,
            guild.id,
            sun_w2.date(),
        )
    mon_w2 = datetime.datetime(2026, 4, 20, 1, 0, tzinfo=datetime.UTC)
    _patch_clock(monkeypatch, mon_w2)
    await ElitesService(db).run_weekly_elites(guild, now=mon_w2)

    await presence.presence_task()
    assert "AliceNick" in bot.presence_history[-1].name, (
        f"Presence status remained stale after Monday rollover: {bot.presence_history[-1].name}"
    )
