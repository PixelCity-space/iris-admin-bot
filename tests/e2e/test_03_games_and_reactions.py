"""E2E Scenarios 13-20: Game Presence, Franchise Aliases, Cleanup, and Reactions."""

import datetime
import logging
from types import SimpleNamespace

import discord

from iris.config import Config
from iris.discord.cogs.events import EventsCog
from tests.e2e.fakes import FakeMessage


def _playing(name: str):
    return SimpleNamespace(type=discord.ActivityType.playing, name=name)


async def test_scenario_13_tracked_game_substring_maps_to_role(e2e_env):
    bot, guild, db, refs = e2e_env
    r_wow = guild.add_role(4001, "WoW", position=2)
    alice = guild.add_member(111, "alice")
    alice.activities = []

    after = guild.get_member(111)
    before = SimpleNamespace(id=alice.id, bot=False, guild=guild, activities=[])
    after.activities = [_playing("World of Warcraft Classic")]

    await bot.tracker.handle_presence_update(before, after)

    assert r_wow in alice.roles
    assert (alice.id, guild.id, "WoW") in bot.tracker.active_sessions
    role_logs = await db.history.get_role_history(guild.id, limit=10)
    assert any(r["role_name"] == "WoW" and r["action"] == "ADDED" for r in role_logs)


async def test_scenario_14_main_and_alt_concurrent_game_session_not_closed_early(e2e_env, monkeypatch):
    bot, guild, db, refs = e2e_env
    main_bob = guild.add_member(100, "main_bob")
    alt_bob = guild.add_member(200, "alt_bob")
    guild.add_role(4002, "Dota2", position=2)
    monkeypatch.setattr(Config, "USER_MAPPING", {alt_bob.id: main_bob.id})

    t0 = datetime.datetime(2026, 12, 13, 20, 0, tzinfo=datetime.timezone.utc)
    now_ref = {"t": t0}
    monkeypatch.setattr("iris.services.game_tracker.utc_now", lambda: now_ref["t"])

    main_bob.activities = [_playing("Dota 2")]
    await bot.tracker.handle_presence_update(
        SimpleNamespace(id=main_bob.id, bot=False, guild=guild, activities=[]),
        main_bob,
    )

    now_ref["t"] = t0 + datetime.timedelta(minutes=5)
    alt_bob.activities = [_playing("Dota 2")]
    await bot.tracker.handle_presence_update(
        SimpleNamespace(id=alt_bob.id, bot=False, guild=guild, activities=[]),
        alt_bob,
    )
    assert bot.tracker.active_players[(main_bob.id, guild.id, "Dota2")] == {main_bob.id, alt_bob.id}

    # Alt closes Dota 2 while Main keeps playing.
    now_ref["t"] = t0 + datetime.timedelta(minutes=8)
    alt_bob.activities = []
    await bot.tracker.handle_presence_update(
        SimpleNamespace(id=alt_bob.id, bot=False, guild=guild, activities=[_playing("Dota 2")]),
        alt_bob,
    )
    assert (main_bob.id, guild.id, "Dota2") in bot.tracker.active_sessions

    # Main stops playing at t0 + 15m -> total 15 minutes logged once.
    now_ref["t"] = t0 + datetime.timedelta(minutes=15)
    main_bob.activities = []
    await bot.tracker.handle_presence_update(
        SimpleNamespace(id=main_bob.id, bot=False, guild=guild, activities=[_playing("Dota 2")]),
        main_bob,
    )
    players = await db.games.get_all_game_players(guild.id)
    dota_rows = [p for p in players if p["role_name"] == "Dota2" and p["user_id"] == main_bob.id]
    assert len(dota_rows) == 1
    assert abs(dota_rows[0]["total_minutes"] - 15.0) < 0.05


async def test_scenario_15_gateway_reconnect_reconciles_games_idempotently(e2e_env):
    bot, guild, db, refs = e2e_env
    alice = guild.add_member(111, "alice")
    guild.add_role(4001, "WoW", position=2)
    guild.add_role(4003, "Stellaris", position=2)

    alice.activities = [_playing("World of Warcraft")]
    await bot.tracker.sync_guild_games_on_ready(guild, [alice])
    assert (alice.id, guild.id, "WoW") in bot.tracker.active_sessions

    # Simulate disconnect during which user switched from WoW to Stellaris, then reconnects.
    alice.activities = [_playing("Stellaris")]
    cog = EventsCog(bot)
    await cog.on_ready()

    assert (alice.id, guild.id, "WoW") not in bot.tracker.active_sessions
    assert (alice.id, guild.id, "Stellaris") in bot.tracker.active_sessions


async def test_scenario_16_empty_game_role_prefix_skips_untracked_roles(e2e_env):
    bot, guild, db, refs = e2e_env
    chrome_role = guild.add_role(4099, "Chrome", position=2)
    alice = guild.add_member(111, "alice")
    alice.activities = [_playing("Chrome")]

    await bot.tracker.handle_presence_update(
        SimpleNamespace(id=alice.id, bot=False, guild=guild, activities=[]),
        alice,
    )
    assert chrome_role not in alice.roles


async def test_scenario_17_inactive_game_cleanup_ignores_manual_and_logs_forbidden(e2e_env):
    bot, guild, db, refs = e2e_env
    r_wow = guild.add_role(4001, "WoW", position=2)
    r_high = guild.add_role(4009, "HighGameRole", position=99)

    alice = guild.add_member(111, "alice", roles=[guild.default_role, r_wow, r_high])
    bob = guild.add_member(222, "bob", roles=[guild.default_role, r_wow])

    stale_ts = (datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(days=31)).replace(tzinfo=None)
    async with db.pool.acquire() as conn:
        await conn.execute(
            "INSERT INTO game_activity (user_id, guild_id, role_name, last_played, total_minutes, bot_assigned) VALUES ($1, $2, 'WoW', $3, 100, 1)",
            alice.id, guild.id, stale_ts,
        )
        await conn.execute(
            "INSERT INTO game_activity (user_id, guild_id, role_name, last_played, total_minutes, bot_assigned) VALUES ($1, $2, 'HighGameRole', $3, 100, 1)",
            alice.id, guild.id, stale_ts,
        )
        await conn.execute(
            "INSERT INTO game_activity (user_id, guild_id, role_name, last_played, total_minutes, bot_assigned) VALUES ($1, $2, 'WoW', $3, 100, 0)",
            bob.id, guild.id, stale_ts,
        )

    await bot.tracker.cleanup_inactive_roles(bot)

    assert r_wow not in alice.roles
    assert r_wow in bob.roles  # Manual role untouched
    assert r_high in alice.roles  # Forbidden did not crash cleanup or delete DB row
    remaining = await db.games.get_inactive_games(guild.id, days=30)
    assert (alice.id, "HighGameRole") in remaining
    assert (alice.id, "WoW") not in remaining


async def test_scenario_18_reaction_to_uncached_message_awards_and_logs_social(e2e_env):
    bot, guild, db, refs = e2e_env
    alice = guild.add_member(111, "alice")
    charlie = guild.add_member(333, "charlie")

    old_msg = FakeMessage(9001, refs["general"], charlie, content="yesterday post")
    refs["general"].messages.append(old_msg)  # Not in bot.cached_messages

    cog = EventsCog(bot)
    payload = SimpleNamespace(
        guild_id=guild.id,
        channel_id=refs["general"].id,
        user_id=alice.id,
        member=alice,
        message_id=old_msg.id,
        emoji="🔥",
    )
    await cog.on_raw_reaction_add(payload)

    alice_data = await db.activity.get_user_data(alice.id, guild.id)
    assert alice_data["reaction_count"] == 1
    assert alice_data["points_total"] == Config.POINTS_REACTION
    social = (await db.activity.get_user_profile_bundle(alice.id, guild.id))["social"]
    assert social["top_emoji"] == "🔥"
    assert social["top_target"] == charlie.id


async def test_scenario_19_alt_reacting_to_main_excludes_self_social_target(e2e_env, monkeypatch):
    bot, guild, db, refs = e2e_env
    main_bob = guild.add_member(100, "main_bob")
    alt_bob = guild.add_member(200, "alt_bob")
    monkeypatch.setattr(Config, "USER_MAPPING", {alt_bob.id: main_bob.id})

    main_msg = FakeMessage(9002, refs["general"], main_bob, content="my own post")
    refs["general"].messages.append(main_msg)

    cog = EventsCog(bot)
    await cog.on_raw_reaction_add(
        SimpleNamespace(
            guild_id=guild.id,
            channel_id=refs["general"].id,
            user_id=alt_bob.id,
            member=alt_bob,
            message_id=main_msg.id,
            emoji="👍",
        )
    )

    social = (await db.activity.get_user_profile_bundle(main_bob.id, guild.id))["social"]
    assert social["top_target"] is None
    main_data = await db.activity.get_user_data(main_bob.id, guild.id)
    assert main_data["reaction_count"] == 1


async def test_scenario_20_reaction_without_history_perm_still_credits_points(e2e_env):
    bot, guild, db, refs = e2e_env
    alice = guild.add_member(111, "alice")
    no_hist = guild.add_channel(
        1099,
        "restricted",
        bot_permissions=discord.Permissions(view_channel=True, send_messages=True, read_message_history=False),
    )

    cog = EventsCog(bot)
    await cog.on_raw_reaction_add(
        SimpleNamespace(
            guild_id=guild.id,
            channel_id=no_hist.id,
            user_id=alice.id,
            member=alice,
            message_id=999999,
            emoji="❤️",
        )
    )

    row = await db.activity.get_user_data(alice.id, guild.id)
    assert row["reaction_count"] == 1
    assert row["points_total"] == Config.POINTS_REACTION


async def test_scenario_96_add_game_minutes_refreshes_last_played_and_prevents_stale_cleanup(e2e_env):
    bot, guild, db, refs = e2e_env
    r_wow = guild.add_role(4001, "WoW", position=2)
    alice = guild.add_member(111, "alice", roles=[guild.default_role, r_wow])

    stale_ts = (datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(days=59)).replace(tzinfo=None)
    async with db.pool.acquire() as conn:
        await conn.execute(
            "INSERT INTO game_activity (user_id, guild_id, role_name, last_played, total_minutes, bot_assigned) VALUES ($1, $2, 'WoW', $3, 60, 1)",
            alice.id, guild.id, stale_ts,
        )

    await db.games.add_game_minutes(alice.id, guild.id, "WoW", 30.0)

    players = await db.games.get_all_game_players(guild.id)
    wow_row = next(p for p in players if p["user_id"] == alice.id and p["role_name"] == "WoW")
    assert abs(wow_row["total_minutes"] - 90.0) < 0.01
    assert wow_row["last_played"] > stale_ts + datetime.timedelta(days=50)

    inactive = await db.games.get_inactive_games(guild.id, days=Config.INACTIVE_GAME_DAYS)
    assert (alice.id, "WoW") not in inactive

    await bot.tracker.cleanup_inactive_roles(bot)
    assert r_wow in alice.roles


async def test_scenario_97_missing_tracked_game_role_logs_warning_once(e2e_env, caplog):
    bot, guild, db, refs = e2e_env
    alice = guild.add_member(111, "alice")
    bob = guild.add_member(222, "bob")

    # WoW is configured in DEFAULT_GAMES, but no Discord role named "WoW" exists in the guild.
    alice.activities = [_playing("World of Warcraft")]
    bob.activities = [_playing("World of Warcraft")]

    with caplog.at_level(logging.WARNING, logger="ActivityBot"):
        await bot.tracker.handle_presence_update(
            SimpleNamespace(id=alice.id, bot=False, guild=guild, activities=[]),
            alice,
        )
        await bot.tracker.handle_presence_update(
            SimpleNamespace(id=bob.id, bot=False, guild=guild, activities=[]),
            bob,
        )

    missing_warnings = [r for r in caplog.records if "Missing Discord role 'WoW'" in r.message]
    assert len(missing_warnings) == 1
    assert (alice.id, guild.id, "WoW") in bot.tracker.active_sessions

