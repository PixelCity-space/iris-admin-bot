"""E2E Scenarios 60-64: Concurrent Multi-Game Sessions, Micro-Launch Filtering, Spotify, and PresenceCog."""

import datetime
from types import SimpleNamespace

import discord

from iris.config import Config
from iris.discord.cogs.presence import PresenceCog


def _act(act_type: discord.ActivityType, name: str):
    return SimpleNamespace(type=act_type, name=name)


async def test_scenario_60_concurrent_two_tracked_games_isolate_sessions(e2e_env, monkeypatch):
    bot, guild, db, refs = e2e_env
    r_wow = guild.add_role(4001, "WoW", position=2)
    r_stel = guild.add_role(4003, "Stellaris", position=2)
    alice = guild.add_member(111, "alice")

    t0 = datetime.datetime(2026, 12, 13, 18, 0, tzinfo=datetime.timezone.utc)
    now_ref = {"t": t0}
    monkeypatch.setattr("iris.services.game_tracker.utc_now", lambda: now_ref["t"])

    alice.activities = [_act(discord.ActivityType.playing, "World of Warcraft"), _act(discord.ActivityType.playing, "Stellaris")]
    await bot.tracker.handle_presence_update(
        SimpleNamespace(id=alice.id, bot=False, guild=guild, activities=[]), alice
    )
    assert r_wow in alice.roles and r_stel in alice.roles

    now_ref["t"] = t0 + datetime.timedelta(minutes=10)
    alice.activities = [_act(discord.ActivityType.playing, "World of Warcraft")]
    await bot.tracker.handle_presence_update(
        SimpleNamespace(
            id=alice.id,
            bot=False,
            guild=guild,
            activities=[_act(discord.ActivityType.playing, "World of Warcraft"), _act(discord.ActivityType.playing, "Stellaris")],
        ),
        alice,
    )

    assert (alice.id, guild.id, "WoW") in bot.tracker.active_sessions
    assert (alice.id, guild.id, "Stellaris") not in bot.tracker.active_sessions
    rows = await db.games.get_all_game_players(guild.id)
    assert any(r["role_name"] == "Stellaris" and abs(r["total_minutes"] - 10.0) < 0.1 for r in rows)


async def test_scenario_61_sub_6s_accidental_game_launch_dropped(e2e_env, monkeypatch):
    bot, guild, db, refs = e2e_env
    alice = guild.add_member(111, "alice")

    t0 = datetime.datetime(2026, 12, 13, 19, 0, tzinfo=datetime.timezone.utc)
    now_ref = {"t": t0}
    monkeypatch.setattr("iris.services.game_tracker.utc_now", lambda: now_ref["t"])

    alice.activities = [_act(discord.ActivityType.playing, "Dota 2")]
    await bot.tracker.handle_presence_update(
        SimpleNamespace(id=alice.id, bot=False, guild=guild, activities=[]), alice
    )

    now_ref["t"] = t0 + datetime.timedelta(seconds=3)
    alice.activities = []
    await bot.tracker.handle_presence_update(
        SimpleNamespace(id=alice.id, bot=False, guild=guild, activities=[_act(discord.ActivityType.playing, "Dota 2")]),
        alice,
    )

    assert await db.games.get_active_game_sessions() == {}
    assert await db.games.get_game_stats_report(guild.id, "alltime") == []


async def test_scenario_62_spotify_logs_minutes_without_role_assignment(e2e_env, monkeypatch):
    bot, guild, db, refs = e2e_env
    r_spot = guild.add_role(4050, "Spotify", position=2)
    alice = guild.add_member(111, "alice")

    t0 = datetime.datetime(2026, 12, 13, 20, 0, tzinfo=datetime.timezone.utc)
    now_ref = {"t": t0}
    monkeypatch.setattr("iris.services.game_tracker.utc_now", lambda: now_ref["t"])

    alice.activities = [_act(discord.ActivityType.listening, "Spotify")]
    await bot.tracker.handle_presence_update(
        SimpleNamespace(id=alice.id, bot=False, guild=guild, activities=[]), alice
    )

    now_ref["t"] = t0 + datetime.timedelta(minutes=12)
    alice.activities = []
    await bot.tracker.handle_presence_update(
        SimpleNamespace(id=alice.id, bot=False, guild=guild, activities=[_act(discord.ActivityType.listening, "Spotify")]),
        alice,
    )

    assert r_spot not in alice.roles
    row = await db.activity.get_user_data(alice.id, guild.id)
    assert abs(row["spotify_minutes"] - 12.0) < 0.05


async def test_scenario_63_non_playing_activity_does_not_trigger_game_tracking(e2e_env):
    bot, guild, db, refs = e2e_env
    r_wow = guild.add_role(4001, "WoW", position=2)
    alice = guild.add_member(111, "alice")

    alice.activities = [
        _act(discord.ActivityType.watching, "World of Warcraft Championship"),
        _act(discord.ActivityType.competing, "Dota Tournament"),
    ]
    await bot.tracker.handle_presence_update(
        SimpleNamespace(id=alice.id, bot=False, guild=guild, activities=[]), alice
    )

    assert r_wow not in alice.roles
    assert bot.tracker.active_sessions == {}


async def test_scenario_64_presence_cog_rotates_and_truncates_long_names(e2e_env, monkeypatch):
    bot, guild, db, refs = e2e_env
    long_name = "SuperUltraLongDisplayNameThatExceeds35Chars"
    alice = guild.add_member(111, "alice", display_name=long_name)

    await db.elites.log_elite_wins_batch([(alice.id, guild.id, "spotify", datetime.date(2026, 12, 7))])
    bot.tracker.active_sessions[(alice.id, guild.id, "WoW")] = datetime.datetime.now(datetime.timezone.utc)

    monkeypatch.setattr(Config, "PRESENCE_ROTATION", ["elites", "stats"])
    cog = PresenceCog(bot)

    await cog.presence_task.coro(cog)
    await cog.presence_task.coro(cog)

    assert len(bot.presence_history) == 2
    assert all(len(a.name) <= 35 for a in bot.presence_history)
    assert bot.presence_history[0].name.endswith("...")

