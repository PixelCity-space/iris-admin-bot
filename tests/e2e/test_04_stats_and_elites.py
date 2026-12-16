"""E2E Scenarios 21-30: Stats (/top, /me) and Weekly Elites & GOAT (/elites)."""

import datetime

import discord

from iris.bot import IrisBot
from iris.config import Config
from iris.discord.cogs.elites import ElitesCog
from iris.discord.cogs.stats import StatsCog
from iris.services.voice_rules import VoiceSession
from iris.ui.spotlight import ModernEliteLogView, ModernElitesView
from iris.ui.views import ModernLeaderboardView, ModernProfileView
from tests.e2e.fakes import FakeInteraction


def _extract_view_texts_and_buttons(view: discord.ui.LayoutView) -> tuple[list[str], dict[str, discord.ui.Button]]:
    container = view.children[0]
    assert isinstance(container, discord.ui.Container)
    texts: list[str] = []
    buttons: dict[str, discord.ui.Button] = {}
    for item in container.children:
        if isinstance(item, discord.ui.TextDisplay):
            texts.append(item.content)
        elif isinstance(item, discord.ui.Section):
            for child in item.children:
                if isinstance(child, discord.ui.TextDisplay):
                    texts.append(child.content)
        elif isinstance(item, discord.ui.ActionRow):
            for b in item.children:
                if isinstance(b, discord.ui.Button) and b.custom_id:
                    buttons[b.custom_id] = b
    return texts, buttons


async def test_scenario_21_me_builds_full_profile_without_leaderboard_scan(e2e_env, monkeypatch):
    bot, guild, db, refs = e2e_env
    alice = guild.add_member(111, "alice", display_name="Alice")
    bob = guild.add_member(222, "bob", display_name="Bob")

    await db.activity.record_message_activity(alice.id, guild.id, refs["general"].id, points=120.0)
    await db.activity.add_spotify_minutes(alice.id, guild.id, 45.0)
    await db.activity.log_reaction_interaction(alice.id, bob.id, guild.id, refs["general"].id, 10, "🔥")
    t_now = datetime.datetime.now(datetime.UTC)
    await db.voice.start_voice_session(alice.id, guild.id, refs["voice1"].id, t_now - datetime.timedelta(minutes=30), 2.0, False, None)
    await db.voice.finalize_voice_session_tx(
        alice.id, guild.id, refs["voice1"].id, t_now, 2.0, False, None, True, overlap_fn=lambda _s: [(bob.id, 30.0)]
    )
    await db.games.add_game_minutes(alice.id, guild.id, "WoW", 90.0)

    bot.voice_tracker.active_sessions[(guild.id, alice.id)] = VoiceSession(
        started_at=datetime.datetime.now(datetime.UTC) - datetime.timedelta(minutes=5),
        multiplier=2.0,
        is_streaming=False,
        stream_name="Voice",
        is_qualified=True,
    )

    calls = {"lb": 0}
    orig_lb = db.stats.get_leaderboard_data

    async def spy_lb(*args, **kwargs):
        calls["lb"] += 1
        return await orig_lb(*args, **kwargs)

    monkeypatch.setattr(db.stats, "get_leaderboard_data", spy_lb)

    cog = StatsCog(bot)
    inter = FakeInteraction(guild, alice)
    await cog.me.callback(cog, inter)

    assert calls["lb"] == 0
    assert len(inter.replies) == 1
    reply = inter.replies[0]
    assert reply["ephemeral"] is True
    assert isinstance(reply["view"], ModernProfileView)
    assert reply["file"] is not None and reply["file"].filename == "chart.png"

    texts, _ = _extract_view_texts_and_buttons(reply["view"])
    joined = "\n".join(texts)
    assert "45" in joined  # Spotify mins
    assert "WoW" in joined
    assert f"<@{bob.id}>" in joined


async def test_scenario_22_non_top10_rank_ignores_alts_and_computes_real_monthly_avg(e2e_env, monkeypatch):
    bot, guild, db, refs = e2e_env
    # Create 22 users; alt account is high-scoring but mapped to user 1 so it must NOT take a rank slot.
    alt = guild.add_member(900, "alt_high")
    main_1 = guild.add_member(1, "user1")
    monkeypatch.setattr(Config, "USER_MAPPING", {alt.id: main_1.id})

    await db.activity.record_message_activity(alt.id, guild.id, refs["general"].id, points=9999.0)
    for uid in range(1, 23):
        m = guild.get_member(uid) or guild.add_member(uid, f"user{uid}")
        await db.activity.record_message_activity(m.id, guild.id, refs["general"].id, points=float(500 - uid * 10))

    # User 22 is outside Top 20; still has 1 real message this month so avg_daily > 0!
    user_22 = guild.get_member(22)
    cog = StatsCog(bot)
    inter = FakeInteraction(guild, user_22)
    await cog.me.callback(cog, inter)

    view = inter.replies[0]["view"]
    texts, _ = _extract_view_texts_and_buttons(view)
    joined = "\n".join(texts)
    assert "#22" in joined
    assert f"{1 / Config.SOCIAL_STATS_DAYS:.1f}" in joined


async def test_scenario_23_zero_activity_safe_empty_states_on_top_and_me(e2e_env):
    bot, guild, db, refs = e2e_env
    dan = guild.add_member(555, "dan")
    cog = StatsCog(bot)

    inter_top = FakeInteraction(guild, dan)
    await cog.top.callback(cog, inter_top, timeframe="weekly")
    assert inter_top.replies[0]["ephemeral"] is True
    assert isinstance(inter_top.replies[0]["view"], ModernLeaderboardView)

    inter_me = FakeInteraction(guild, dan)
    await cog.me.callback(cog, inter_me)
    assert inter_me.replies[0]["ephemeral"] is True
    assert isinstance(inter_me.replies[0]["view"], ModernProfileView)


async def test_scenario_24_top_buttons_switch_timeframes_and_open_profile(e2e_env):
    bot, guild, db, refs = e2e_env
    alice = guild.add_member(111, "alice")
    await db.activity.record_message_activity(alice.id, guild.id, refs["general"].id, points=100.0)

    cog = StatsCog(bot)
    inter_top = FakeInteraction(guild, alice)
    await cog.top.callback(cog, inter_top, timeframe="weekly")
    _, btns = _extract_view_texts_and_buttons(inter_top.replies[0]["view"])
    assert btns["top:weekly:weekly"].disabled is True

    inter_btn = FakeInteraction(
        guild, alice, interaction_type=discord.InteractionType.component, data={"custom_id": "top:weekly:monthly"}
    )
    await cog.on_interaction(inter_btn)
    assert len(inter_btn.edits) == 1
    assert isinstance(inter_btn.edits[0]["view"], ModernLeaderboardView)

    inter_me_btn = FakeInteraction(
        guild, alice, interaction_type=discord.InteractionType.component, data={"custom_id": "top:monthly:show_me"}
    )
    await cog.on_interaction(inter_me_btn)
    assert len(inter_me_btn.replies) == 1
    assert inter_me_btn.replies[0]["ephemeral"] is True
    assert isinstance(inter_me_btn.replies[0]["view"], ModernProfileView)


async def test_scenario_25_cooldown_error_sends_localized_ephemeral_notice(e2e_env):
    bot, guild, db, refs = e2e_env
    alice = guild.add_member(111, "alice")
    inter = FakeInteraction(guild, alice)
    err = discord.app_commands.CommandOnCooldown(
        discord.app_commands.Cooldown(1, 10.0), retry_after=7.4
    )
    await IrisBot._on_app_command_error(bot, inter, err)

    assert len(inter.replies) == 1
    assert inter.replies[0]["ephemeral"] is True
    assert "7.4" in inter.replies[0]["content"]


async def test_scenario_26_monday_elites_run_silently_once_per_day(e2e_env, monkeypatch):
    bot, guild, db, refs = e2e_env
    alice = guild.add_member(111, "alice")

    # Seed Elite roles config (role_id=0 -> _setup_roles will create real FakeRoles!)
    monkeypatch.setattr(
        Config,
        "ELITE_ROLES",
        {
            "spotify": {"role_id": 0, "name": "SpotiViber", "color": "0x1DB954"},
            "godgamer": {"role_id": 0, "name": "GodGamer", "color": "0xE74C3C"},
            "streamer": {"role_id": 0, "name": "Streamer", "color": "0x9B59B6"},
            "media": {"role_id": 0, "name": "MemeLord", "color": "0xF1C40F"},
            "hall_of_fame": {"role_id": 0, "name": "GOAT", "color": "0xFFD700"},
        },
    )
    monkeypatch.setattr("iris.discord.role_provisioning.persist_elite_role_ids", lambda _cfg, updates: True)

    monday = datetime.datetime(2026, 12, 14, 0, 15, tzinfo=datetime.UTC)
    monkeypatch.setattr("iris.discord.cogs.elites.utc_now", lambda: monday)

    last_week_day = datetime.date(2026, 12, 10)
    async with db.pool.acquire() as conn:
        await conn.execute(
            "INSERT INTO daily_stats (user_id, guild_id, channel_id, date, spotify_minutes, media_count) VALUES ($1, $2, 0, $3, 120, 5)",
            alice.id,
            guild.id,
            last_week_day,
        )

    cog = ElitesCog(bot)
    await cog.weekly_elites_task.coro(cog)

    wins = await db.elites.get_elite_wins(alice.id, guild.id)
    assert wins.get("spotify") == 1
    assert wins.get("media") == 1
    assert set(wins.keys()) == {"spotify", "media"}
    assert all(len(c.messages) == 0 for c in guild.text_channels)

    # Second tick same Monday must NOT duplicate wins.
    await cog.weekly_elites_task.coro(cog)
    wins_after = await db.elites.get_elite_wins(alice.id, guild.id)
    assert wins_after == wins


async def test_scenario_27_excluded_top_candidate_skipped_for_next_eligible(e2e_env, monkeypatch):
    bot, guild, db, refs = e2e_env
    alice = guild.add_member(111, "alice", roles=[guild.default_role, refs["r_s1"]])
    bob = guild.add_member(222, "bob")

    monday = datetime.datetime(2026, 12, 14, 0, 15, tzinfo=datetime.UTC)
    monkeypatch.setattr("iris.discord.cogs.elites.utc_now", lambda: monday)
    monkeypatch.setattr(
        Config,
        "ELITE_ROLES",
        {
            "spotify": {"role_id": guild.add_role(6001, "SpotiViber", position=2).id, "name": "SpotiViber", "color": "0x1DB954"},
            "godgamer": {"role_id": guild.add_role(6002, "GodGamer", position=2).id, "name": "GodGamer", "color": "0xE74C3C"},
            "streamer": {"role_id": guild.add_role(6003, "Streamer", position=2).id, "name": "Streamer", "color": "0x9B59B6"},
            "media": {"role_id": guild.add_role(6004, "MemeLord", position=2).id, "name": "MemeLord", "color": "0xF1C40F"},
            "hall_of_fame": {"role_id": guild.add_role(6005, "GOAT", position=2).id, "name": "GOAT", "color": "0xFFD700"},
        },
    )

    last_week = datetime.date(2026, 12, 10)
    async with db.pool.acquire() as conn:
        await conn.execute(
            "INSERT INTO daily_stats (user_id, guild_id, channel_id, date, spotify_minutes) VALUES ($1, $2, 0, $3, 500)",
            alice.id, guild.id, last_week,
        )
        await conn.execute(
            "INSERT INTO daily_stats (user_id, guild_id, channel_id, date, spotify_minutes) VALUES ($1, $2, 0, $3, 120)",
            bob.id, guild.id, last_week,
        )

    cog = ElitesCog(bot)
    await cog.service.run_weekly_elites(guild, now=monday)

    last_elites = await db.elites.get_last_elites(guild.id)
    assert last_elites["spotify"] == bob.id


async def test_scenario_28_multi_category_monday_win_triggers_goat_role(e2e_env, monkeypatch):
    bot, guild, db, refs = e2e_env
    alice = guild.add_member(111, "alice")
    r_spot = guild.add_role(6001, "SpotiViber", position=2)
    r_stream = guild.add_role(6003, "Streamer", position=2)
    r_hof = guild.add_role(6005, "GOAT", position=2)

    monkeypatch.setattr(Config, "ELITE_WIN_THRESHOLD", 5)
    monkeypatch.setattr(
        Config,
        "ELITE_ROLES",
        {
            "spotify": {"role_id": r_spot.id, "name": "SpotiViber", "color": "0x1DB954"},
            "godgamer": {"role_id": guild.add_role(6002, "GodGamer", position=2).id, "name": "GodGamer", "color": "0xE74C3C"},
            "streamer": {"role_id": r_stream.id, "name": "Streamer", "color": "0x9B59B6"},
            "media": {"role_id": guild.add_role(6004, "MemeLord", position=2).id, "name": "MemeLord", "color": "0xF1C40F"},
            "hall_of_fame": {"role_id": r_hof.id, "name": "GOAT", "color": "0xFFD700"},
        },
    )

    # Seed 3 historical wins in prior weeks -> winning 2 categories today hits 5!
    await db.elites.log_elite_wins_batch(
        [(alice.id, guild.id, "spotify", datetime.date(2026, 11, 2 + i * 7)) for i in range(3)]
    )

    monday = datetime.datetime(2026, 12, 14, 0, 15, tzinfo=datetime.UTC)
    async with db.pool.acquire() as conn:
        await conn.execute(
            "INSERT INTO daily_stats (user_id, guild_id, channel_id, date, spotify_minutes, stream_minutes) VALUES ($1, $2, 0, $3, 100, 80)",
            alice.id, guild.id, datetime.date(2026, 12, 10),
        )

    cog = ElitesCog(bot)
    await cog.service.run_weekly_elites(guild, now=monday)

    assert r_spot in alice.roles and r_stream in alice.roles
    assert r_hof in alice.roles


async def test_scenario_29_elites_command_midweek_and_tab_switch(e2e_env, monkeypatch):
    bot, guild, db, refs = e2e_env
    alice = guild.add_member(111, "alice", display_name="Alice")
    bob = guild.add_member(222, "bob", display_name="Bob")

    wednesday = datetime.datetime(2026, 12, 16, 12, 0, tzinfo=datetime.UTC)
    monkeypatch.setattr("iris.discord.cogs.elites.utc_now", lambda: wednesday)

    today_d = datetime.date(2026, 12, 16)
    async with db.pool.acquire() as conn:
        await conn.execute(
            "INSERT INTO daily_stats (user_id, guild_id, channel_id, date, spotify_minutes) VALUES ($1, $2, 0, $3, 45)",
            alice.id, guild.id, today_d,
        )
        await conn.execute(
            "INSERT INTO daily_stats (user_id, guild_id, channel_id, date, spotify_minutes) VALUES ($1, $2, 0, $3, 120)",
            bob.id, guild.id, today_d,
        )
    await db.elites.log_elite_wins_batch(
        [(bob.id, guild.id, "spotify", datetime.date(2026, 11, 2 + w * 7)) for w in range(5)]
    )

    cog = ElitesCog(bot)
    inter = FakeInteraction(guild, alice)
    await cog.elites.callback(cog, inter)

    weekly_view = inter.replies[0]["view"]
    assert isinstance(weekly_view, ModernElitesView)
    texts, btns = _extract_view_texts_and_buttons(weekly_view)
    joined = "\n".join(texts)
    assert "45" in joined and "120" in joined
    assert btns["elites:weekly"].disabled is True

    inter_tab = FakeInteraction(
        guild, alice, interaction_type=discord.InteractionType.component, data={"custom_id": "elites:leaderboard"}
    )
    await cog.on_interaction(inter_tab)
    lb_view = inter_tab.edits[0]["view"]
    assert isinstance(lb_view, ModernEliteLogView)
    lb_texts, lb_btns = _extract_view_texts_and_buttons(lb_view)
    assert any("Bob" in t and "Icon" in t for t in lb_texts)
    assert lb_btns["elites:leaderboard"].disabled is True


async def test_scenario_30_fresh_week_empty_elites_card_renders_valid_buttons(e2e_env):
    bot, guild, db, refs = e2e_env
    alice = guild.add_member(111, "alice")

    cog = ElitesCog(bot)
    inter = FakeInteraction(guild, alice)
    await cog.elites.callback(cog, inter)

    view = inter.replies[0]["view"]
    assert isinstance(view, ModernElitesView)
    texts, btns = _extract_view_texts_and_buttons(view)
    assert len(texts) >= 3
    assert "elites:weekly" in btns and "elites:leaderboard" in btns


async def test_spotlight_weekly_view_renders_role_badge_runner_up_and_countdown(e2e_env, monkeypatch):
    bot, guild, db, _refs = e2e_env
    r_spot = guild.add_role(6001, "Soundtrack", color=0x1DB954)
    r_gg = guild.add_role(6002, "GodGamer", color=0xFFD700)
    monkeypatch.setattr(
        Config,
        "ELITE_ROLES",
        {
            "spotify": {"role_id": r_spot.id, "name": "Soundtrack", "color": "0x1DB954"},
            "godgamer": {"role_id": r_gg.id, "name": "GodGamer", "color": "0xFFD700"},
        },
    )

    silur = guild.add_member(111, "silur", display_name="Silur")
    shady = guild.add_member(222, "shady", display_name="Shady")
    wednesday = datetime.datetime(2026, 12, 16, 12, 0, tzinfo=datetime.UTC)
    monkeypatch.setattr("iris.discord.cogs.elites.utc_now", lambda: wednesday)

    today_d = datetime.date(2026, 12, 16)
    async with db.pool.acquire() as conn:
        await conn.execute(
            "INSERT INTO daily_stats (user_id, guild_id, channel_id, date, spotify_minutes, game_minutes) "
            "VALUES ($1, $2, 0, $3, 210, 100), ($4, $2, 0, $3, 185, 100)",
            silur.id, guild.id, today_d, shady.id,
        )

    cog = ElitesCog(bot)
    inter = FakeInteraction(guild, shady)
    await cog.elites.callback(cog, inter)

    reply = inter.replies[0]
    am = reply["allowed_mentions"]
    assert am is not None and am.roles is False and am.users is False

    view = reply["view"]
    texts, _btns = _extract_view_texts_and_buttons(view)
    joined = "\n".join(texts)

    expected_close_ts = int(datetime.datetime(2026, 12, 21, 0, 0, tzinfo=datetime.UTC).timestamp())
    assert f"<t:{expected_close_ts}:R>" in joined
    assert "12.14.–12.20." in joined
    assert f"<@&{r_spot.id}>" in joined
    assert "Silur" in joined and "210p" in joined
    assert "Shady" in joined and "185p" in joined and "-25p" in joined
    assert f"<@&{r_gg.id}>" in joined
    assert "döntetlen" in joined

