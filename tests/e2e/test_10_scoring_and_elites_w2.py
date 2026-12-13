"""E2E Scenarios 65-75: Message Scoring Caps, Alt /me, Elite Variety, Role Handover, and Missing Roles."""

import datetime
from types import SimpleNamespace

import discord

from iris.config import Config
from iris.discord.cogs.elites import ElitesCog
from iris.discord.cogs.events import EventsCog
from iris.discord.cogs.stats import StatsCog
from iris.services.activity import ActivityProcessor
from iris.ui.views import ModernEliteLogView, ModernProfileView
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
        elif isinstance(item, discord.ui.ActionRow):
            for b in item.children:
                if isinstance(b, discord.ui.Button) and b.custom_id:
                    buttons[b.custom_id] = b
    return texts, buttons


async def test_scenario_65_long_message_caps_length_bonus_at_max(e2e_env):
    bot, guild, db, refs = e2e_env
    alice = guild.add_member(111, "alice")
    bob = guild.add_member(222, "bob")
    cog = EventsCog(bot)

    varied_wall = " ".join(f"word{i}" for i in range(80))
    await cog.on_message(FakeMessage(101, refs["general"], alice, content=varied_wall))
    alice_row = await db.activity.get_user_data(alice.id, guild.id)
    expected = Config.POINTS_MESSAGE_BASE + Config.POINTS_MESSAGE_MAX
    assert abs(alice_row["points_total"] - expected) < 1e-4

    char_spam = "x" * 2000
    await cog.on_message(FakeMessage(102, refs["general"], bob, content=char_spam))
    bob_row = await db.activity.get_user_data(bob.id, guild.id)
    assert bob_row["points_total"] < Config.POINTS_MESSAGE_BASE + 0.5


async def test_scenario_66_multiple_media_links_and_attachments_grant_single_bonus(e2e_env):
    bot, guild, db, refs = e2e_env
    alice = guild.add_member(111, "alice")
    cog = EventsCog(bot)

    content = "https://imgur.com/1 https://imgur.com/2 https://imgur.com/3"
    atts = [SimpleNamespace(url="https://cdn/1.png"), SimpleNamespace(url="https://cdn/2.png")]
    await cog.on_message(FakeMessage(102, refs["general"], alice, content=content, attachments=atts))

    row = await db.activity.get_user_data(alice.id, guild.id)
    expected = ActivityProcessor.calculate_message_points(content) + Config.POINTS_MEDIA_BONUS
    assert row["media_count"] == 1
    assert abs(row["points_total"] - expected) < 1e-4


async def test_scenario_67_cdn_image_query_is_media_while_plain_keyword_is_not(e2e_env):
    m1 = FakeMessage(103, SimpleNamespace(id=1, guild=None), SimpleNamespace(id=1, bot=False), content="https://cdn.host/pic.webp?size=1024")
    m2 = FakeMessage(104, SimpleNamespace(id=1, guild=None), SimpleNamespace(id=1, bot=False), content="I like youtube videos and imgur memes")
    assert ActivityProcessor.is_media(m1) is True
    assert ActivityProcessor.is_media(m2) is False


async def test_scenario_68_leaderboard_respects_limit_and_excludes_zero_point_spotify_users(e2e_env):
    bot, guild, db, refs = e2e_env
    # 15 scored users + 1 Spotify-only user (points_total = 0).
    for uid in range(1, 16):
        m = guild.add_member(uid, f"user{uid}")
        await db.activity.record_message_activity(m.id, guild.id, refs["general"].id, points=float(uid * 10))
    spot_only = guild.add_member(99, "spotify_only")
    await db.activity.add_spotify_minutes(spot_only.id, guild.id, 500.0)

    top, _ = await bot.engine.get_leaderboard(guild, timeframe="alltime")
    assert len(top) == Config.LEADERBOARD_LIMIT
    assert all(e.user_id != spot_only.id for e in top)
    assert top[0].user_id == 15


async def test_scenario_69_alt_running_me_shows_main_account_profile(e2e_env, monkeypatch):
    bot, guild, db, refs = e2e_env
    main_bob = guild.add_member(100, "main_bob", display_name="MainBob")
    alt_bob = guild.add_member(200, "alt_bob", display_name="AltBob")
    monkeypatch.setattr(Config, "USER_MAPPING", {alt_bob.id: main_bob.id})

    await db.activity.record_message_activity(main_bob.id, guild.id, refs["general"].id, points=250.0)
    await db.games.add_game_minutes(main_bob.id, guild.id, "WoW", 75.0)

    cog = StatsCog(bot)
    inter = FakeInteraction(guild, alt_bob)
    await cog.me.callback(cog, inter)

    view = inter.replies[0]["view"]
    assert isinstance(view, ModernProfileView)
    texts, _ = _extract_texts_and_buttons(view)
    joined = "\n".join(texts)
    assert "MainBob" in joined
    assert "250.00" in joined
    assert "WoW" in joined


async def test_scenario_70_repeated_top_timeframe_clicks_track_active_disabled_button(e2e_env):
    bot, guild, db, refs = e2e_env
    alice = guild.add_member(111, "alice")
    await db.activity.record_message_activity(alice.id, guild.id, refs["general"].id, points=50.0)

    cog = StatsCog(bot)
    for src, target in [("alltime", "weekly"), ("weekly", "monthly"), ("monthly", "alltime")]:
        inter = FakeInteraction(
            guild, alice, interaction_type=discord.InteractionType.component, data={"custom_id": f"top:{src}:{target}"}
        )
        await cog.on_interaction(inter)
        _, btns = _extract_texts_and_buttons(inter.edits[0]["view"])
        assert btns[f"top:{target}:{target}"].disabled is True
        for other in {"weekly", "monthly", "alltime"} - {target}:
            assert btns[f"top:{target}:{other}"].disabled is False


async def test_scenario_71_variety_elites_require_minimum_minutes_per_game(e2e_env, monkeypatch):
    bot, guild, db, refs = e2e_env
    monkeypatch.setattr(Config, "VARIETY_MIN_MINUTES", 30)
    alice = guild.add_member(111, "alice")
    bob = guild.add_member(222, "bob")

    today = datetime.date(2026, 12, 10)
    async with db.pool.acquire() as conn:
        for idx in range(5):
            await conn.execute(
                "INSERT INTO daily_game_stats (user_id, guild_id, game_name, date, minutes) VALUES ($1, $2, $3, $4, 10)",
                alice.id, guild.id, f"Game{idx}", today,
            )
        for idx in range(2):
            await conn.execute(
                "INSERT INTO daily_game_stats (user_id, guild_id, game_name, date, minutes) VALUES ($1, $2, $3, $4, 40)",
                bob.id, guild.id, f"BobGame{idx}", today,
            )

    stats = await db.elites.get_weekly_elite_stats(guild.id, today - datetime.timedelta(days=1), today)
    assert len(stats["gamer_variety"]) == 1
    assert stats["gamer_variety"][0]["user_id"] == bob.id
    assert stats["gamer_variety"][0]["variety"] == 2


async def test_scenario_72_outgoing_winner_loses_role_when_category_has_zero_activity_next_week(e2e_env, monkeypatch):
    bot, guild, db, refs = e2e_env
    r_spot = guild.add_role(6001, "SpotiViber", position=2)
    r_stream = guild.add_role(6003, "Streamer", position=2)
    alice = guild.add_member(111, "alice")
    charlie = guild.add_member(333, "charlie", roles=[guild.default_role, r_stream])

    monkeypatch.setattr(
        Config,
        "ELITE_ROLES",
        {
            "spotify": {"role_id": r_spot.id, "name": "SpotiViber", "color": "0x1DB954"},
            "godgamer": {"role_id": guild.add_role(6002, "GodGamer", position=2).id, "name": "GodGamer", "color": "0xE74C3C"},
            "streamer": {"role_id": r_stream.id, "name": "Streamer", "color": "0x9B59B6"},
            "media": {"role_id": guild.add_role(6004, "MemeLord", position=2).id, "name": "MemeLord", "color": "0xF1C40F"},
            "hall_of_fame": {"role_id": guild.add_role(6005, "GOAT", position=2).id, "name": "GOAT", "color": "0xFFD700"},
        },
    )

    # Charlie won streamer last week; this week nobody streamed, only Alice listened to Spotify.
    await db.elites.log_elite_win(charlie.id, guild.id, "streamer", datetime.date(2026, 12, 7))
    async with db.pool.acquire() as conn:
        await conn.execute(
            "INSERT INTO daily_stats (user_id, guild_id, channel_id, date, spotify_minutes) VALUES ($1, $2, 0, $3, 60)",
            alice.id, guild.id, datetime.date(2026, 12, 10),
        )

    monday = datetime.datetime(2026, 12, 14, 0, 15, tzinfo=datetime.timezone.utc)
    monkeypatch.setattr("iris.discord.cogs.elites.utc_now", lambda: monday)

    cog = ElitesCog(bot)
    await cog._run_elite_logic(guild)

    assert r_stream not in charlie.roles
    assert r_spot in alice.roles


async def test_scenario_73_winning_both_gamer_categories_logs_two_wins_cleanly(e2e_env, monkeypatch):
    bot, guild, db, refs = e2e_env
    alice = guild.add_member(111, "alice")
    r_gg = guild.add_role(6002, "GodGamer", position=2)
    r_var = guild.add_role(6006, "VarietyGamer", position=2)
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

    last_week = datetime.date(2026, 12, 10)
    async with db.pool.acquire() as conn:
        await conn.execute(
            "INSERT INTO daily_stats (user_id, guild_id, channel_id, date, game_minutes) VALUES ($1, $2, 0, $3, 120)",
            alice.id, guild.id, last_week,
        )
        await conn.execute(
            "INSERT INTO daily_game_stats (user_id, guild_id, game_name, date, minutes) VALUES ($1, $2, 'WoW', $3, 60)",
            alice.id, guild.id, last_week,
        )

    monday = datetime.datetime(2026, 12, 14, 0, 15, tzinfo=datetime.timezone.utc)
    monkeypatch.setattr("iris.discord.cogs.elites.utc_now", lambda: monday)

    cog = ElitesCog(bot)
    await cog._run_elite_logic(guild)

    wins = await db.elites.get_elite_wins(alice.id, guild.id)
    assert wins.get("gamer_total") == 1 and wins.get("gamer_variety") == 1
    assert r_gg in alice.roles and r_var in alice.roles


async def test_scenario_74_deleted_elite_role_in_guild_does_not_abort_other_categories(e2e_env, monkeypatch):
    bot, guild, db, refs = e2e_env
    alice = guild.add_member(111, "alice")
    r_spot = guild.add_role(6001, "SpotiViber", position=2)
    # 60999 does NOT exist in guild.roles!
    monkeypatch.setattr(
        Config,
        "ELITE_ROLES",
        {
            "spotify": {"role_id": r_spot.id, "name": "SpotiViber", "color": "0x1DB954"},
            "godgamer": {"role_id": 60999, "name": "DeletedGamer", "color": "0xE74C3C"},
            "streamer": {"role_id": guild.add_role(6003, "Streamer", position=2).id, "name": "Streamer", "color": "0x9B59B6"},
            "media": {"role_id": guild.add_role(6004, "MemeLord", position=2).id, "name": "MemeLord", "color": "0xF1C40F"},
            "hall_of_fame": {"role_id": guild.add_role(6005, "GOAT", position=2).id, "name": "GOAT", "color": "0xFFD700"},
        },
    )

    last_week = datetime.date(2026, 12, 10)
    async with db.pool.acquire() as conn:
        await conn.execute(
            "INSERT INTO daily_stats (user_id, guild_id, channel_id, date, spotify_minutes, game_minutes) VALUES ($1, $2, 0, $3, 90, 200)",
            alice.id, guild.id, last_week,
        )

    monday = datetime.datetime(2026, 12, 14, 0, 15, tzinfo=datetime.timezone.utc)
    monkeypatch.setattr("iris.discord.cogs.elites.utc_now", lambda: monday)

    # Simulate create_role blocked by missing manage_roles while add_roles still works on existing roles
    async def forbidden_create_role(**kwargs):
        raise discord.Forbidden(SimpleNamespace(status=403, reason="Forbidden"), "No manage_roles")

    monkeypatch.setattr(guild, "create_role", forbidden_create_role)
    cog = ElitesCog(bot)
    await cog._run_elite_logic(guild)

    assert r_spot in alice.roles
    assert (await db.elites.get_elite_wins(alice.id, guild.id)).get("spotify") == 1


async def test_scenario_75_goat_ranking_handles_departed_member_gracefully(e2e_env):
    bot, guild, db, refs = e2e_env
    alice = guild.add_member(111, "alice")
    await db.elites.log_elite_win(99999, guild.id, "spotify", datetime.date(2026, 11, 9))

    cog = ElitesCog(bot)
    inter = FakeInteraction(
        guild, alice, interaction_type=discord.InteractionType.component, data={"custom_id": "elites:leaderboard"}
    )
    await cog.on_interaction(inter)

    view = inter.edits[0]["view"]
    assert isinstance(view, ModernEliteLogView)
    texts, _ = _extract_texts_and_buttons(view)
    assert any("99999" in t for t in texts)


async def test_scenario_90_zero_value_categories_never_produce_winners(e2e_env, monkeypatch):
    bot, guild, db, refs = e2e_env
    alice = guild.add_member(111, "alice")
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
            "hall_of_fame": {"role_id": guild.add_role(6005, "GOAT", position=2).id, "name": "GOAT", "color": "0xFFD700"},
        },
    )

    last_week = datetime.date(2026, 12, 10)
    async with db.pool.acquire() as conn:
        await conn.execute(
            "INSERT INTO daily_stats (user_id, guild_id, channel_id, date, messages, points) VALUES ($1, $2, 0, $3, 50, 50)",
            alice.id, guild.id, last_week,
        )
        await conn.execute(
            "INSERT INTO daily_game_stats (user_id, guild_id, game_name, date, minutes) VALUES ($1, $2, 'WoW', $3, 10)",
            alice.id, guild.id, last_week,
        )

    stats = await db.elites.get_weekly_elite_stats(
        guild.id, datetime.date(2026, 12, 7), datetime.date(2026, 12, 13)
    )
    assert stats == {
        "spotify": [],
        "gamer_total": [],
        "gamer_variety": [],
        "streamer": [],
        "media": [],
    }

    monday = datetime.datetime(2026, 12, 14, 0, 15, tzinfo=datetime.timezone.utc)
    monkeypatch.setattr("iris.discord.cogs.elites.utc_now", lambda: monday)
    cog = ElitesCog(bot)
    await cog._run_elite_logic(guild)

    assert await db.elites.get_elite_wins(alice.id, guild.id) == {}


async def test_scenario_91_deterministic_tie_breaking_uses_total_points_and_game_minutes(e2e_env, monkeypatch):
    bot, guild, db, refs = e2e_env
    alice = guild.add_member(111, "alice")
    bob = guild.add_member(222, "bob")
    charlie = guild.add_member(333, "charlie")
    monkeypatch.setattr(Config, "VARIETY_MIN_MINUTES", 30)

    day = datetime.date(2026, 12, 10)
    async with db.pool.acquire() as conn:
        for member, pts in ((alice, 100), (bob, 250), (charlie, 250)):
            await conn.execute(
                "INSERT INTO daily_stats (user_id, guild_id, channel_id, date, spotify_minutes, points) VALUES ($1, $2, 0, $3, 60, $4)",
                member.id, guild.id, day, pts,
            )
        for game_idx, game in enumerate(("WoW", "CS2")):
            await conn.execute(
                "INSERT INTO daily_game_stats (user_id, guild_id, game_name, date, minutes) VALUES ($1, $2, $3, $4, 40)",
                alice.id, guild.id, game, day,
            )
            await conn.execute(
                "INSERT INTO daily_game_stats (user_id, guild_id, game_name, date, minutes) VALUES ($1, $2, $3, $4, $5)",
                bob.id, guild.id, game, day, 90 if game_idx == 0 else 60,
            )
            await conn.execute(
                "INSERT INTO daily_game_stats (user_id, guild_id, game_name, date, minutes) VALUES ($1, $2, $3, $4, $5)",
                charlie.id, guild.id, game, day, 90 if game_idx == 0 else 60,
            )

    stats = await db.elites.get_weekly_elite_stats(
        guild.id, datetime.date(2026, 12, 7), datetime.date(2026, 12, 13)
    )
    assert [row[0] for row in stats["spotify"]] == [bob.id, charlie.id, alice.id]
    assert [row[0] for row in stats["gamer_variety"]] == [bob.id, charlie.id, alice.id]


async def test_scenario_92_repeat_winner_keeps_role_without_remove_or_readd(e2e_env, monkeypatch):
    bot, guild, db, refs = e2e_env
    r_spot = guild.add_role(6001, "SpotiViber", position=2)
    alice = guild.add_member(111, "alice", roles=[r_spot])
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

    async with db.pool.acquire() as conn:
        await conn.execute(
            "INSERT INTO daily_stats (user_id, guild_id, channel_id, date, spotify_minutes) VALUES ($1, $2, 0, $3, 120)",
            alice.id, guild.id, datetime.date(2026, 12, 10),
        )

    role_ops: list[tuple[str, int]] = []
    orig_remove = alice.remove_roles
    orig_add = alice.add_roles

    async def spy_remove(*roles, **kwargs):
        for role in roles:
            role_ops.append(("remove", role.id))
        await orig_remove(*roles, **kwargs)

    async def spy_add(*roles, **kwargs):
        for role in roles:
            role_ops.append(("add", role.id))
        await orig_add(*roles, **kwargs)

    monkeypatch.setattr(alice, "remove_roles", spy_remove)
    monkeypatch.setattr(alice, "add_roles", spy_add)

    monday = datetime.datetime(2026, 12, 14, 0, 15, tzinfo=datetime.timezone.utc)
    monkeypatch.setattr("iris.discord.cogs.elites.utc_now", lambda: monday)
    cog = ElitesCog(bot)
    await cog._run_elite_logic(guild)

    assert r_spot in alice.roles
    assert (await db.elites.get_elite_wins(alice.id, guild.id)).get("spotify") == 1
    assert ("remove", r_spot.id) not in role_ops
    assert ("add", r_spot.id) not in role_ops


async def test_scenario_93_solo_voice_stream_video_and_alt_only_room_award_zero_points(e2e_env, monkeypatch):
    bot, guild, db, refs = e2e_env
    alice = guild.add_member(111, "alice")
    alt_alice = guild.add_member(211, "alt_alice")
    bob = guild.add_member(222, "bob")
    monkeypatch.setattr(Config, "USER_MAPPING", {alt_alice.id: alice.id})

    t0 = datetime.datetime(2026, 12, 13, 18, 0, tzinfo=datetime.timezone.utc)
    now_ref = {"t": t0}
    monkeypatch.setattr("iris.services.voice_tracker.utc_now", lambda: now_ref["t"])

    # Solo streaming + video in empty room -> 0 points and 0 stream_minutes.
    b, a = move_member_voice(alice, refs["voice1"], self_stream=True, self_video=True)
    await bot.voice_tracker.handle_voice_state_update(alice, b, a)

    now_ref["t"] = t0 + datetime.timedelta(minutes=10)
    b_alt, a_alt = move_member_voice(alt_alice, refs["voice1"], self_stream=True, self_video=True)
    await bot.voice_tracker.handle_voice_state_update(alt_alice, b_alt, a_alt)

    # Own alt in the same room still does not count as a peer -> still 0 points/stream after 10 more mins.
    now_ref["t"] = t0 + datetime.timedelta(minutes=20)
    row_before_peer = await db.activity.get_user_data(alice.id, guild.id)
    assert row_before_peer is None or (row_before_peer["points_total"] == 0 and row_before_peer["stream_minutes"] == 0)

    # Human peer Bob joins for 5 mins -> stream + video + base voice rate activates cleanly.
    b_bob, a_bob = move_member_voice(bob, refs["voice1"])
    await bot.voice_tracker.handle_voice_state_update(bob, b_bob, a_bob)

    now_ref["t"] = t0 + datetime.timedelta(minutes=25)
    b_leave, a_leave = move_member_voice(bob, None)
    await bot.voice_tracker.handle_voice_state_update(bob, b_leave, a_leave)

    row = await db.activity.get_user_data(alice.id, guild.id)
    expected_pts = 5 * (Config.POINTS_VOICE + Config.POINTS_STREAM_BONUS + Config.POINTS_VIDEO_BONUS)
    assert abs(row["points_total"] - expected_pts) < 0.05
    assert abs(row["stream_minutes"] - 5.0) < 0.05
    assert abs(row["qualified_voice_minutes"] - 5.0) < 0.05


async def test_scenario_94_reaction_spam_per_message_dedup_and_cooldown_enforced(e2e_env, monkeypatch):
    bot, guild, db, refs = e2e_env
    alice = guild.add_member(111, "alice")
    alt_alice = guild.add_member(211, "alt_alice")
    bob = guild.add_member(222, "bob")
    monkeypatch.setattr(Config, "USER_MAPPING", {alt_alice.id: alice.id})
    monkeypatch.setattr(Config, "REACTION_COOLDOWN_SECONDS", 15)

    m1 = FakeMessage(9101, refs["general"], bob, content="msg 1")
    m2 = FakeMessage(9102, refs["general"], bob, content="msg 2")
    m3 = FakeMessage(9103, refs["general"], bob, content="msg 3")
    refs["general"].messages.extend([m1, m2, m3])

    t0 = datetime.datetime(2026, 12, 13, 19, 0, tzinfo=datetime.timezone.utc)
    now_ref = {"t": t0}
    monkeypatch.setattr("iris.discord.cogs.events.utc_now", lambda: now_ref["t"])

    cog = EventsCog(bot)

    def _payload(actor, msg, emoji):
        return SimpleNamespace(
            guild_id=guild.id,
            channel_id=refs["general"].id,
            user_id=actor.id,
            member=actor,
            message_id=msg.id,
            emoji=emoji,
        )

    # 1) First reaction to m1 -> awarded.
    await cog.on_raw_reaction_add(_payload(alice, m1, "🔥"))

    # 2) Same message spam (different emoji + alt account), even past cooldown -> ignored.
    now_ref["t"] = t0 + datetime.timedelta(seconds=20)
    await cog.on_raw_reaction_add(_payload(alice, m1, "❤️"))
    await cog.on_raw_reaction_add(_payload(alt_alice, m1, "👍"))

    # 3) Different message m2 after cooldown -> awarded; m3 only 5s later -> throttled.
    await cog.on_raw_reaction_add(_payload(alice, m2, "🔥"))
    now_ref["t"] = t0 + datetime.timedelta(seconds=25)
    await cog.on_raw_reaction_add(_payload(alice, m3, "😂"))

    # 4) m3 after another 20s -> awarded.
    now_ref["t"] = t0 + datetime.timedelta(seconds=45)
    await cog.on_raw_reaction_add(_payload(alice, m3, "😂"))

    row = await db.activity.get_user_data(alice.id, guild.id)
    assert row["reaction_count"] == 3
    assert abs(row["points_total"] - (3 * Config.POINTS_REACTION)) < 1e-4


async def test_scenario_95_copy_paste_repeated_words_and_duplicate_messages_blocked(e2e_env, monkeypatch):
    bot, guild, db, refs = e2e_env
    alice = guild.add_member(111, "alice")
    bob = guild.add_member(222, "bob")
    monkeypatch.setattr(Config, "MESSAGE_DUPLICATE_WINDOW_SECONDS", 300)

    t0 = datetime.datetime(2026, 12, 13, 20, 0, tzinfo=datetime.timezone.utc)
    now_ref = {"t": t0}
    monkeypatch.setattr("iris.discord.cogs.events.utc_now", lambda: now_ref["t"])

    cog = EventsCog(bot)

    # Repeated-word spam collapses to unique words ("copy paste").
    await cog.on_message(FakeMessage(9201, refs["general"], bob, content="copy paste " * 100))
    bob_row = await db.activity.get_user_data(bob.id, guild.id)
    assert bob_row["points_total"] < Config.POINTS_MESSAGE_BASE + 0.5

    # Exact duplicate text copy-paste within window grants only 1 message award, not 3.
    paragraph = " ".join(f"topic{i}" for i in range(60))
    await cog.on_message(FakeMessage(9202, refs["general"], alice, content=paragraph))
    now_ref["t"] = t0 + datetime.timedelta(seconds=10)
    await cog.on_message(FakeMessage(9203, refs["general"], alice, content=paragraph))
    await cog.on_message(FakeMessage(9204, refs["general"], alice, content=f"  {paragraph.upper()}  "))

    row_mid = await db.activity.get_user_data(alice.id, guild.id)
    assert row_mid["message_count"] == 1

    # Once duplicate window expires, same text counts again.
    now_ref["t"] = t0 + datetime.timedelta(seconds=310)
    await cog.on_message(FakeMessage(9205, refs["general"], alice, content=paragraph))
    row_after = await db.activity.get_user_data(alice.id, guild.id)
    assert row_after["message_count"] == 2
