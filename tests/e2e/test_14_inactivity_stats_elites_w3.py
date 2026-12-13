"""E2E Wave 3 Scenarios 115-127: Inactivity Edge Cases, Stats/Charts/Profile, and Elites/GOAT."""

import datetime
from types import SimpleNamespace

import discord

from iris.config import Config, Messages
from iris.discord.cogs.elites import ElitesCog
from iris.discord.cogs.events import EventsCog
from iris.discord.cogs.stats import StatsCog
from iris.ui.views import ModernEliteLogView, ModernElitesView, ModernProfileView
from tests.e2e.harness import FakeInteraction, FakeMessage, move_member_voice


def _extract_texts_and_buttons(view: discord.ui.LayoutView) -> tuple[list[str], dict[str, discord.ui.Button]]:
    container = view.children[0]
    texts: list[str] = []
    buttons: dict[str, discord.ui.Button] = {}
    for item in container.children:
        if isinstance(item, discord.ui.TextDisplay):
            texts.append(item.content)
        elif isinstance(item, discord.ui.Section):
            for child in item.children:
                if isinstance(child, discord.ui.TextDisplay):
                    texts.append(child.content)
                elif hasattr(child, "content"):
                    texts.append(child.content)
        elif isinstance(item, discord.ui.ActionRow):
            for b in item.children:
                if isinstance(b, discord.ui.Button) and b.custom_id:
                    buttons[b.custom_id] = b
    return texts, buttons


async def test_scenario_115_stage_1_member_returning_via_reaction_transitions_and_clears(e2e_env, monkeypatch):
    bot, guild, db, refs = e2e_env
    charlie = guild.add_member(112, "charlie", roles=[guild.default_role, refs["r_s1"]])

    t0 = datetime.datetime(2026, 12, 13, 12, 0, tzinfo=datetime.timezone.utc)
    now_ref = {"t": t0}
    monkeypatch.setattr("iris.discord.cogs.events.utc_now", lambda: now_ref["t"])
    monkeypatch.setattr("iris.services.inactivity.utc_now", lambda: now_ref["t"])

    cog = EventsCog(bot)
    await cog.on_raw_reaction_add(
        SimpleNamespace(
            guild_id=guild.id,
            channel_id=refs["general"].id,
            user_id=charlie.id,
            member=charlie,
            message_id=9801,
            emoji="🔥",
        )
    )
    assert refs["r_s1"] not in charlie.roles and refs["r_s2"] in charlie.roles

    now_ref["t"] = t0 + datetime.timedelta(seconds=65)
    await cog.on_raw_reaction_add(
        SimpleNamespace(
            guild_id=guild.id,
            channel_id=refs["general"].id,
            user_id=charlie.id,
            member=charlie,
            message_id=9802,
            emoji="👍",
        )
    )
    assert refs["r_s2"] not in charlie.roles
    row = await db.activity.get_user_data(charlie.id, guild.id)
    assert row["returned_at"] is None


async def test_scenario_116_stage_2_expired_grace_cleared_by_sweep_without_stage_1(e2e_env, monkeypatch):
    bot, guild, db, refs = e2e_env
    charlie = guild.add_member(112, "charlie", roles=[guild.default_role, refs["r_s2"]])
    now = datetime.datetime(2026, 12, 13, 12, 0, tzinfo=datetime.timezone.utc)
    monkeypatch.setattr("iris.services.inactivity.utc_now", lambda: now)

    eight_days_ago = (now - datetime.timedelta(days=8)).replace(tzinfo=None)
    async with db.pool.acquire() as conn:
        await conn.execute(
            "INSERT INTO user_activity (user_id, guild_id, last_active, returned_at) VALUES ($1, $2, $3, $4)",
            charlie.id, guild.id, eight_days_ago, eight_days_ago,
        )

    await bot.inactivity.run_inactivity_check([guild])
    assert refs["r_s2"] not in charlie.roles
    assert refs["r_s1"] not in charlie.roles
    row = await db.activity.get_user_data(charlie.id, guild.id)
    assert row["returned_at"] is None


async def test_scenario_117_departed_main_with_active_alt_promotes_alt_and_renders_me(e2e_env, monkeypatch):
    bot, guild, db, refs = e2e_env
    main_id = 100
    alt_bob = guild.add_member(200, "alt_bob", display_name="AltBob", roles=[guild.default_role, refs["r_s1"]])
    monkeypatch.setattr(Config, "USER_MAPPING", {alt_bob.id: main_id})

    events_cog = EventsCog(bot)
    await events_cog.on_message(FakeMessage(11701, refs["general"], alt_bob, content="alt keeping server alive"))

    assert refs["r_s1"] not in alt_bob.roles and refs["r_s2"] in alt_bob.roles
    stats_cog = StatsCog(bot)
    inter = FakeInteraction(guild, alt_bob)
    await stats_cog.me.callback(stats_cog, inter)

    view = inter.replies[0]["view"]
    assert isinstance(view, ModernProfileView)
    texts, _ = _extract_texts_and_buttons(view)
    assert "AltBob" in "\n".join(texts)


async def test_scenario_118_deleted_stage_roles_do_not_crash_inactivity_sweep(e2e_env, monkeypatch):
    bot, guild, db, refs = e2e_env
    alice = guild.add_member(111, "alice")
    old_ts = (datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(days=20)).replace(tzinfo=None)
    async with db.pool.acquire() as conn:
        await conn.execute(
            "INSERT INTO user_activity (user_id, guild_id, last_active, points_total) VALUES ($1, $2, $3, 10)",
            alice.id, guild.id, old_ts,
        )

    monkeypatch.setattr(Config, "STAGE_2_ROLE_ID", 999999)
    await bot.inactivity.run_inactivity_check([guild])
    assert refs["r_s1"] in alice.roles

    monkeypatch.setattr(Config, "STAGE_1_ROLE_ID", 999998)
    await bot.inactivity.run_inactivity_check([guild])


async def test_scenario_119_brand_new_zero_activity_user_me_does_not_display_none_rank(e2e_env):
    bot, guild, db, refs = e2e_env
    dave = guild.add_member(444, "dave", display_name="Dave")

    cog = StatsCog(bot)
    inter = FakeInteraction(guild, dave)
    await cog.me.callback(cog, inter)

    reply = inter.replies[0]
    if reply.get("view") is not None:
        texts, _ = _extract_texts_and_buttons(reply["view"])
        assert "None" not in "\n".join(texts)
    else:
        assert reply["content"] == Messages.ERR_NO_DATA


async def test_scenario_120_top_live_voice_distinguishes_scored_peer_from_zero_point_solo(e2e_env, monkeypatch):
    bot, guild, db, refs = e2e_env
    alice = guild.add_member(111, "alice")
    bob = guild.add_member(222, "bob")
    charlie = guild.add_member(333, "charlie")

    await db.activity.record_message_activity(alice.id, guild.id, refs["general"].id, points=10.0)
    await db.activity.record_message_activity(bob.id, guild.id, refs["general"].id, points=10.0)

    t0 = datetime.datetime(2026, 12, 13, 15, 0, tzinfo=datetime.timezone.utc)
    now_ref = {"t": t0}
    monkeypatch.setattr("iris.services.voice_tracker.utc_now", lambda: now_ref["t"])
    monkeypatch.setattr("iris.services.stats.utc_now", lambda: now_ref["t"])

    move_member_voice(charlie, refs["voice1"])
    b1, a1 = move_member_voice(alice, refs["voice1"])
    await bot.voice_tracker.handle_voice_state_update(alice, b1, a1)
    b2, a2 = move_member_voice(bob, refs["voice2"])
    await bot.voice_tracker.handle_voice_state_update(bob, b2, a2)

    now_ref["t"] = t0 + datetime.timedelta(minutes=10)
    cog = StatsCog(bot)
    inter = FakeInteraction(guild, alice)
    await cog.top.callback(cog, inter, timeframe="alltime")

    texts, _ = _extract_texts_and_buttons(inter.replies[0]["view"])
    joined = "\n".join(texts)
    assert "30.00" in joined
    assert "10.00" in joined


async def test_scenario_121_me_with_daily_stats_and_live_voice_generates_chart_png(e2e_env, monkeypatch):
    bot, guild, db, refs = e2e_env
    alice = guild.add_member(111, "alice")
    bob = guild.add_member(222, "bob")

    today = datetime.datetime.now(datetime.timezone.utc).date()
    async with db.pool.acquire() as conn:
        await conn.execute(
            "INSERT INTO user_activity (user_id, guild_id, points_total, message_count) VALUES ($1, $2, 120, 10)",
            alice.id, guild.id,
        )
        for offset, pts in ((2, 30), (1, 45), (0, 45)):
            await conn.execute(
                "INSERT INTO daily_stats (user_id, guild_id, channel_id, date, points, voice_minutes) VALUES ($1, $2, 0, $3, $4, 15)",
                alice.id, guild.id, today - datetime.timedelta(days=offset), pts,
            )

    move_member_voice(bob, refs["voice1"])
    b, a = move_member_voice(alice, refs["voice1"])
    await bot.voice_tracker.handle_voice_state_update(alice, b, a)

    cog = StatsCog(bot)
    inter = FakeInteraction(guild, alice)
    await cog.me.callback(cog, inter)

    reply = inter.replies[0]
    assert reply["file"] is not None
    assert reply["file"].filename == "chart.png"
    assert len(reply["file"].fp.getvalue()) > 100


async def test_scenario_122_alt_clicking_show_me_on_top_opens_main_profile(e2e_env, monkeypatch):
    bot, guild, db, refs = e2e_env
    main_bob = guild.add_member(100, "main_bob", display_name="MainBob")
    alt_bob = guild.add_member(200, "alt_bob", display_name="AltBob")
    monkeypatch.setattr(Config, "USER_MAPPING", {alt_bob.id: main_bob.id})

    await db.activity.record_message_activity(main_bob.id, guild.id, refs["general"].id, points=320.0)
    cog = StatsCog(bot)
    inter = FakeInteraction(
        guild, alt_bob, interaction_type=discord.InteractionType.component, data={"custom_id": "top:weekly:show_me"}
    )
    await cog.on_interaction(inter)

    view = inter.replies[0]["view"]
    assert isinstance(view, ModernProfileView)
    texts, _ = _extract_texts_and_buttons(view)
    assert "MainBob" in "\n".join(texts)


async def test_scenario_123_spotify_only_user_appears_in_me_while_leaderboard_is_empty(e2e_env):
    bot, guild, db, refs = e2e_env
    alice = guild.add_member(111, "alice")
    await db.activity.add_spotify_minutes(alice.id, guild.id, 180.0)

    cog = StatsCog(bot)
    inter_me = FakeInteraction(guild, alice)
    await cog.me.callback(cog, inter_me)
    me_texts, _ = _extract_texts_and_buttons(inter_me.replies[0]["view"])
    assert "180" in "\n".join(me_texts)

    inter_top = FakeInteraction(guild, alice)
    await cog.top.callback(cog, inter_top, timeframe="alltime")
    top_texts, _ = _extract_texts_and_buttons(inter_top.replies[0]["view"])
    assert Messages.LB_EMPTY in "\n".join(top_texts)


async def test_scenario_124_elite_eligibility_skips_departed_and_excluded_for_third_place(e2e_env, monkeypatch):
    bot, guild, db, refs = e2e_env
    r_spot = guild.add_role(6001, "SpotiViber", position=2)
    excluded = guild.add_member(222, "excluded", roles=[guild.default_role, refs["r_s1"]])
    charlie = guild.add_member(333, "charlie")

    monkeypatch.setattr(
        Config,
        "ELITE_ROLES",
        {
            "spotify": {"role_id": r_spot.id, "name": "SpotiViber", "color": "0x1DB954"},
            "godgamer": {"role_id": guild.add_role(6002, "GodGamer", position=2).id, "name": "GodGamer", "color": "0xE74C3C"},
            "variety": {"role_id": guild.add_role(6006, "VarietyGamer", position=2).id, "name": "VarietyGamer", "color": "0xE67E22"},
            "streamer": {"role_id": guild.add_role(6003, "Streamer", position=2).id, "name": "Streamer", "color": "0x9B59B6"},
            "media": {"role_id": guild.add_role(6004, "MemeLord", position=2).id, "name": "MemeLord", "color": "0xF1C40F"},
            "hall_of_fame": {"role_id": guild.add_role(6005, "GOAT", position=2).id, "name": "GOAT", "color": "0xFFD700"},
        },
    )

    last_week = datetime.date(2026, 12, 10)
    async with db.pool.acquire() as conn:
        for uid, mins in ((999999, 500), (excluded.id, 300), (charlie.id, 100)):
            await conn.execute(
                "INSERT INTO daily_stats (user_id, guild_id, channel_id, date, spotify_minutes) VALUES ($1, $2, 0, $3, $4)",
                uid, guild.id, last_week, mins,
            )

    monday = datetime.datetime(2026, 12, 14, 0, 15, tzinfo=datetime.timezone.utc)
    monkeypatch.setattr("iris.discord.cogs.elites.utc_now", lambda: monday)
    cog = ElitesCog(bot)
    await cog._run_elite_logic(guild)

    assert r_spot in charlie.roles and r_spot not in excluded.roles
    assert (await db.elites.get_elite_wins(charlie.id, guild.id)).get("spotify") == 1


async def test_scenario_125_mixed_category_5th_win_auto_creates_and_assigns_goat_role(e2e_env, monkeypatch):
    bot, guild, db, refs = e2e_env
    alice = guild.add_member(111, "alice")
    monkeypatch.setattr(Config, "ELITE_WIN_THRESHOLD", 5)
    monkeypatch.setattr(Config, "VARIETY_MIN_MINUTES", 30)
    monkeypatch.setattr(
        Config,
        "ELITE_ROLES",
        {
            "spotify": {"role_id": guild.add_role(6001, "SpotiViber", position=2).id, "name": "SpotiViber", "color": "0x1DB954"},
            "godgamer": {"role_id": guild.add_role(6002, "GodGamer", position=2).id, "name": "GodGamer", "color": "0xE74C3C"},
            "variety": {"role_id": guild.add_role(6006, "VarietyGamer", position=2).id, "name": "VarietyGamer", "color": "0xE67E22"},
            "streamer": {"role_id": guild.add_role(6003, "Streamer", position=2).id, "name": "Streamer", "color": "0x9B59B6"},
            "media": {"role_id": guild.add_role(6004, "MemeLord", position=2).id, "name": "MemeLord", "color": "0xF1C40F"},
            "hall_of_fame": {"role_id": 0, "name": "GOAT", "color": "0xFFD700"},
        },
    )

    for cat, offset in (("spotify", 28), ("spotify", 21), ("media", 14), ("streamer", 7)):
        await db.elites.log_elite_win(alice.id, guild.id, cat, datetime.date(2026, 12, 7) - datetime.timedelta(days=offset))

    async with db.pool.acquire() as conn:
        await conn.execute(
            "INSERT INTO daily_game_stats (user_id, guild_id, game_name, date, minutes) VALUES ($1, $2, 'WoW', $3, 45)",
            alice.id, guild.id, datetime.date(2026, 12, 10),
        )

    monday = datetime.datetime(2026, 12, 14, 0, 15, tzinfo=datetime.timezone.utc)
    monkeypatch.setattr("iris.discord.cogs.elites.utc_now", lambda: monday)
    cog = ElitesCog(bot)
    await cog._run_elite_logic(guild)

    goat_role = discord.utils.get(guild.roles, name="GOAT")
    var_role = discord.utils.get(guild.roles, name="VarietyGamer")
    assert goat_role is not None and goat_role in alice.roles
    assert var_role in alice.roles


async def test_scenario_126_losing_variety_while_retaining_godgamer_strips_only_variety(e2e_env, monkeypatch):
    bot, guild, db, refs = e2e_env
    r_gg = guild.add_role(6002, "GodGamer", position=2)
    r_var = guild.add_role(6006, "VarietyGamer", position=2)
    alice = guild.add_member(111, "alice", roles=[guild.default_role, r_gg, r_var])
    bob = guild.add_member(222, "bob")

    monkeypatch.setattr(Config, "VARIETY_MIN_MINUTES", 30)
    monkeypatch.setattr(
        Config,
        "ELITE_ROLES",
        {
            "spotify": {"role_id": guild.add_role(6001, "SpotiViber", position=2).id, "name": "SpotiViber", "color": "0x1DB954"},
            "godgamer": {"role_id": r_gg.id, "name": "GodGamer", "color": "0xE74C3C"},
            "variety": {"role_id": r_var.id, "name": "VarietyGamer", "color": "0xE67E22"},
            "streamer": {"role_id": guild.add_role(6003, "Streamer", position=2).id, "name": "Streamer", "color": "0x9B59B6"},
            "media": {"role_id": guild.add_role(6004, "MemeLord", position=2).id, "name": "MemeLord", "color": "0xF1C40F"},
            "hall_of_fame": {"role_id": guild.add_role(6005, "GOAT", position=2).id, "name": "GOAT", "color": "0xFFD700"},
        },
    )

    prev_monday = datetime.date(2026, 12, 7)
    await db.elites.log_elite_win(alice.id, guild.id, "gamer_total", prev_monday)
    await db.elites.log_elite_win(alice.id, guild.id, "gamer_variety", prev_monday)

    day = datetime.date(2026, 12, 10)
    async with db.pool.acquire() as conn:
        await conn.execute(
            "INSERT INTO daily_stats (user_id, guild_id, channel_id, date, game_minutes) VALUES ($1, $2, 0, $3, 300)",
            alice.id, guild.id, day,
        )
        await conn.execute(
            "INSERT INTO daily_game_stats (user_id, guild_id, game_name, date, minutes) VALUES ($1, $2, 'WoW', $3, 300)",
            alice.id, guild.id, day,
        )
        for g in ("WoW", "Dota2"):
            await conn.execute(
                "INSERT INTO daily_game_stats (user_id, guild_id, game_name, date, minutes) VALUES ($1, $2, $3, $4, 40)",
                bob.id, guild.id, g, day,
            )

    monday = datetime.datetime(2026, 12, 14, 0, 15, tzinfo=datetime.timezone.utc)
    monkeypatch.setattr("iris.discord.cogs.elites.utc_now", lambda: monday)
    cog = ElitesCog(bot)
    await cog._run_elite_logic(guild)

    assert r_gg in alice.roles
    assert r_var not in alice.roles and r_var in bob.roles


async def test_scenario_127_elites_weekly_progress_and_goat_leaderboard_tab_ranking(e2e_env, monkeypatch):
    bot, guild, db, refs = e2e_env
    alice = guild.add_member(111, "alice", display_name="Alice")
    bob = guild.add_member(222, "bob", display_name="Bob")
    monkeypatch.setattr(Config, "ELITE_WIN_THRESHOLD", 5)

    base = datetime.date(2026, 11, 2)
    for i in range(3):
        await db.elites.log_elite_win(alice.id, guild.id, "spotify", base + datetime.timedelta(days=7 * i))
    for i in range(6):
        await db.elites.log_elite_win(bob.id, guild.id, "media", base + datetime.timedelta(days=7 * i))

    cog = ElitesCog(bot)
    inter1 = FakeInteraction(guild, alice)
    await cog.elites.callback(cog, inter1)
    view1 = inter1.replies[0]["view"]
    assert isinstance(view1, ModernElitesView)
    t1, _ = _extract_texts_and_buttons(view1)
    assert "3/5" in "\n".join(t1)

    inter2 = FakeInteraction(
        guild, alice, interaction_type=discord.InteractionType.component, data={"custom_id": "elites:leaderboard"}
    )
    await cog.on_interaction(inter2)
    view2 = inter2.edits[0]["view"]
    assert isinstance(view2, ModernEliteLogView)
    t2, _ = _extract_texts_and_buttons(view2)
    joined2 = "\n".join(t2)
    assert joined2.index(bob.display_name) < joined2.index(alice.display_name)
