"""Wave 5 Adversarial E2E Scenarios (20 - 44): Stats, Export, Elites, Panels, Notifications, Archive & Audit."""

import datetime
import json
from types import SimpleNamespace

import discord

from iris.config import Config
from iris.discord.cogs.analytics import AnalyticsCog
from iris.discord.cogs.archive import ArchiveCog
from iris.discord.cogs.boost import BoostCog
from iris.discord.cogs.elites import ElitesCog
from iris.discord.cogs.events import EventsCog
from iris.discord.cogs.export import ExportCog
from iris.discord.cogs.logging import LoggingCog
from iris.discord.cogs.reaction_roles import ReactionRolesCog
from iris.discord.cogs.stats import StatsCog
from iris.services.elites import ElitesService
from tests.e2e.fakes import FakeInteraction, FakeMessage, move_member_voice


def _log_card_texts(msg: FakeMessage) -> list[str]:
    assert msg.view is not None and not msg.embeds
    container = msg.view.children[0]
    assert isinstance(container, discord.ui.Container)
    texts: list[str] = []
    for item in container.children:
        if isinstance(item, discord.ui.TextDisplay):
            texts.append(item.content)
        elif isinstance(item, discord.ui.Section):
            for child in item.children:
                if isinstance(child, discord.ui.TextDisplay):
                    texts.append(child.content)
    return texts


class _FakeCustomEmoji:
    def __init__(self, emoji_id: int, name: str, animated: bool = False):
        self.id = emoji_id
        self.name = name
        self.animated = animated

    def __str__(self) -> str:
        prefix = "a" if self.animated else ""
        return f"<{prefix}:{self.name}:{self.id}>"


def _walk_components(items):
    out = []
    for item in items:
        out.append(item)
        children = getattr(item, "children", None)
        if children:
            out.extend(_walk_components(children))
    return out


# ---------------------------------------------------------------------------
# Feature: Leaderboards, Profiles, Charts & Owner Exports (20 - 26)
# ---------------------------------------------------------------------------


async def test_w5_20_spotify_only_user_clicking_my_rank_on_populated_top(e2e_env):
    bot, guild, db, refs = e2e_env
    alice = guild.add_member(111, "alice")
    bob = guild.add_member(222, "bob")

    await db.activity.record_message_activity(alice.id, guild.id, refs["general"].id, points=50.0)
    await db.activity.add_spotify_minutes(bob.id, guild.id, 45.0)

    stats_cog = StatsCog(bot)
    inter_top = FakeInteraction(guild, bob)
    await stats_cog.top.callback(stats_cog, inter_top, timeframe="alltime")
    view_top = inter_top.replies[0]["view"]
    top_text = "\n".join(getattr(c, "content", "") for c in _walk_components(view_top.children))
    assert "alice" in top_text.lower() or f"<@{alice.id}>" in top_text
    assert f"<@{bob.id}>" not in top_text

    inter_me = FakeInteraction(
        guild,
        bob,
        interaction_type=discord.InteractionType.component,
        data={"custom_id": "top:alltime:show_me"},
    )
    await stats_cog.on_interaction(inter_me)
    view_me = inter_me.replies[0]["view"]
    me_text = "\n".join(getattr(c, "content", "") for c in _walk_components(view_me.children))
    assert "45" in me_text


async def test_w5_21_ten_day_old_points_appear_in_monthly_and_alltime_but_not_weekly(e2e_env):
    bot, guild, db, refs = e2e_env
    alice = guild.add_member(111, "alice")
    bob = guild.add_member(222, "bob")

    ten_days_ago = datetime.datetime.now(datetime.UTC).date() - datetime.timedelta(days=10)
    old_ts = (datetime.datetime.now(datetime.UTC) - datetime.timedelta(days=10)).replace(tzinfo=None)
    async with db.pool.acquire() as conn:
        await conn.execute(
            "INSERT INTO user_activity (user_id, guild_id, last_active, message_count, points_total) VALUES ($1, $2, $3, 50, 500.0)",
            alice.id,
            guild.id,
            old_ts,
        )
        await conn.execute(
            "INSERT INTO daily_stats (user_id, guild_id, channel_id, date, messages, points) VALUES ($1, $2, $3, $4, 50, 500.0)",
            alice.id,
            guild.id,
            refs["general"].id,
            ten_days_ago,
        )

    await db.activity.record_message_activity(bob.id, guild.id, refs["general"].id, points=20.0)

    stats_cog = StatsCog(bot)
    inter_w = FakeInteraction(guild, alice)
    await stats_cog.top.callback(stats_cog, inter_w, timeframe="weekly")
    w_text = "\n".join(getattr(c, "content", "") for c in _walk_components(inter_w.replies[0]["view"].children))
    assert f"<@{bob.id}>" in w_text and f"<@{alice.id}>" not in w_text

    inter_m = FakeInteraction(
        guild,
        alice,
        interaction_type=discord.InteractionType.component,
        data={"custom_id": "top:weekly:monthly"},
    )
    await stats_cog.on_interaction(inter_m)
    m_text = "\n".join(getattr(c, "content", "") for c in _walk_components(inter_m.edits[0]["view"].children))
    assert f"<@{alice.id}>" in m_text and f"<@{bob.id}>" in m_text


async def test_w5_22_eleventh_ranked_user_gets_exact_rank_11_outside_top_10(e2e_env):
    bot, guild, db, refs = e2e_env
    members = [guild.add_member(1000 + i, f"user_{i}") for i in range(12)]
    for i, m in enumerate(members):
        await db.activity.record_message_activity(m.id, guild.id, refs["general"].id, points=float((12 - i) * 10))

    target = members[10]  # 20 pts -> rank #11
    top_10, _ = await bot.engine.get_leaderboard(guild, timeframe="alltime")
    assert len(top_10) == 10
    assert all(entry.user_id != target.id for entry in top_10)

    bundle = await bot.engine.get_full_profile_bundle(guild, target)
    assert bundle["profile"].rank == 11


async def test_w5_23_alt_and_main_different_channels_combine_for_me_favorite_room(e2e_env, monkeypatch):
    bot, guild, db, refs = e2e_env
    alice = guild.add_member(111, "alice")
    alice_alt = guild.add_member(112, "alice_alt")
    ch_memes = guild.add_channel(1055, "memes")
    monkeypatch.setattr(Config, "USER_MAPPING", {alice_alt.id: alice.id})

    events_cog = EventsCog(bot)
    for i in range(5):
        await events_cog.on_message(FakeMessage(92000 + i, refs["general"], alice, content=f"gen {i}"))
    for i in range(15):
        await events_cog.on_message(FakeMessage(92100 + i, ch_memes, alice, content=f"meme {i}"))
    for i in range(20):
        await events_cog.on_message(FakeMessage(92200 + i, refs["general"], alice_alt, content=f"altgen {i}"))

    bundle = await bot.engine.get_full_profile_bundle(guild, alice)
    assert bundle["social"]["top_channel"] == refs["general"].id


async def test_w5_24_export_members_flags_alt_and_merges_live_voice_minutes(e2e_env, monkeypatch):
    bot, guild, db, refs = e2e_env
    owner = guild.add_member(1, "owner")
    alice = guild.add_member(111, "alice")
    alice_alt = guild.add_member(112, "alice_alt")
    bob = guild.add_member(222, "bob")
    monkeypatch.setattr(Config, "USER_MAPPING", {alice_alt.id: alice.id})

    t0 = datetime.datetime.now(datetime.UTC) - datetime.timedelta(minutes=10)
    monkeypatch.setattr("iris.services.voice_tracker.utc_now", lambda: t0)
    await db.activity.add_voice_minutes(alice.id, guild.id, refs["voice1"].id, 30.0)
    move_member_voice(bob, refs["voice1"])
    b1, a1 = move_member_voice(alice, refs["voice1"])
    await bot.voice_tracker.handle_voice_state_update(alice, b1, a1)

    export_cog = ExportCog(bot)
    inter = FakeInteraction(guild, owner)
    await export_cog.export_data.callback(export_cog, inter, section="members", days=30)

    payload = json.loads(inter.replies[0]["file"].fp.read().decode("utf-8"))
    by_uid = {m["user_id"]: m for m in payload["members"]}
    assert by_uid[alice.id]["is_alt"] is False
    assert by_uid[alice_alt.id]["is_alt"] is True
    assert by_uid[alice_alt.id]["main_user_id"] == alice.id
    assert by_uid[alice.id]["stats"]["voice_minutes"] >= 39.5


async def test_w5_25_server_analysis_dedication_ranks_by_average_session_duration(e2e_env):
    bot, guild, db, refs = e2e_env
    alice = guild.add_member(111, "alice")
    bob = guild.add_member(222, "bob")
    now = datetime.datetime.now(datetime.UTC)

    for i in range(10):
        start = now - datetime.timedelta(minutes=200 + i * 10)
        await db.voice.start_voice_session(alice.id, guild.id, refs["voice1"].id, start, 2.0, False, None)
        await db.voice.finalize_voice_session_tx(
            alice.id, guild.id, refs["voice1"].id, start + datetime.timedelta(minutes=2), 2.0, False, None, True
        )

    await db.voice.start_voice_session(bob.id, guild.id, refs["voice1"].id, now - datetime.timedelta(minutes=60), 2.0, False, None)
    await db.voice.finalize_voice_session_tx(bob.id, guild.id, refs["voice1"].id, now, 2.0, False, None, True)

    raw_avg = await db.analytics.get_top_average_voice_duration(guild.id, days=30)
    assert raw_avg[0][0] == bob.id and abs(raw_avg[0][1] - 60.0) < 0.05
    assert raw_avg[1][0] == alice.id and abs(raw_avg[1][1] - 2.0) < 0.05

    analytics_cog = AnalyticsCog(bot)
    inter = FakeInteraction(guild, alice)
    await analytics_cog.server_analysis.callback(analytics_cog, inter, type="dedication", timeframe="30")
    assert inter.replies[0]["file"].filename == "dedication_bars.png"


async def test_w5_26_server_analysis_caches_isolate_timeframes(e2e_env, monkeypatch):
    bot, guild, db, refs = e2e_env
    alice = guild.add_member(111, "alice")
    now = datetime.datetime.now(datetime.UTC)
    await db.voice.start_voice_session(alice.id, guild.id, refs["voice1"].id, now - datetime.timedelta(minutes=15), 2.0, False, None)
    await db.voice.finalize_voice_session_tx(alice.id, guild.id, refs["voice1"].id, now, 2.0, False, None, True)

    seen_days: list[int | None] = []
    orig = db.analytics.get_voice_usage_raw

    async def spy_voice(gid, days=None):
        seen_days.append(days)
        return await orig(gid, days)

    monkeypatch.setattr(db.analytics, "get_voice_usage_raw", spy_voice)
    cog = AnalyticsCog(bot)
    await cog.server_analysis.callback(cog, FakeInteraction(guild, alice), type="voice", timeframe="7")
    await cog.server_analysis.callback(cog, FakeInteraction(guild, alice), type="voice", timeframe="30")
    assert seen_days == [7, 30]


# ---------------------------------------------------------------------------
# Feature: Weekly Spotlight (/elites) & Automated Role Sync (27 - 32)
# ---------------------------------------------------------------------------


async def test_w5_27_monday_afternoon_recovery_still_executes_weekly_elites(e2e_env, monkeypatch):
    bot, guild, db, refs = e2e_env
    alice = guild.add_member(111, "alice")
    r_spot = guild.add_role(7010, "SpotiViber", position=2)
    monkeypatch.setattr(
        Config,
        "ELITE_ROLES",
        {"spotify": {"role_id": r_spot.id, "name": "SpotiViber", "color": "0x1DB954"}},
    )

    last_mon = datetime.date(2026, 12, 7)
    await db.elites.log_elite_wins_batch([(alice.id, guild.id, "spotify", last_mon)])
    friday = datetime.date(2026, 12, 11)
    async with db.pool.acquire() as conn:
        await conn.execute(
            "INSERT INTO daily_stats (user_id, guild_id, channel_id, date, spotify_minutes) VALUES ($1, $2, 0, $3, 90.0)",
            alice.id,
            guild.id,
            friday,
        )

    service = ElitesService(db)
    monday_afternoon = datetime.datetime(2026, 12, 14, 14, 15, tzinfo=datetime.UTC)
    await service.run_weekly_elites(guild, now=monday_afternoon)

    wins = await db.elites.get_elite_wins(alice.id, guild.id)
    assert wins.get("spotify") == 2
    assert r_spot in alice.roles


async def test_w5_28_monday_morning_activity_does_not_leak_into_previous_weeks_run(e2e_env, monkeypatch):
    bot, guild, db, _refs = e2e_env
    alice = guild.add_member(111, "alice")
    bob = guild.add_member(222, "bob")
    r_spot = guild.add_role(7020, "SpotiViber", position=2)
    monkeypatch.setattr(
        Config,
        "ELITE_ROLES",
        {"spotify": {"role_id": r_spot.id, "name": "SpotiViber", "color": "0x1DB954"}},
    )

    friday = datetime.date(2026, 12, 11)
    monday = datetime.date(2026, 12, 14)
    async with db.pool.acquire() as conn:
        await conn.execute(
            "INSERT INTO daily_stats (user_id, guild_id, channel_id, date, spotify_minutes) VALUES ($1, $2, 0, $3, 60.0)",
            alice.id,
            guild.id,
            friday,
        )
        await conn.execute(
            "INSERT INTO daily_stats (user_id, guild_id, channel_id, date, spotify_minutes) VALUES ($1, $2, 0, $3, 120.0)",
            bob.id,
            guild.id,
            monday,
        )

    service = ElitesService(db)
    await service.run_weekly_elites(guild, now=datetime.datetime(2026, 12, 14, 10, 0, tzinfo=datetime.UTC))
    assert r_spot in alice.roles and r_spot not in bob.roles


async def test_w5_29_variety_counts_only_min_30m_games_while_total_sums_all(e2e_env, monkeypatch):
    bot, guild, db, _refs = e2e_env
    alice = guild.add_member(111, "alice")
    await db.games.add_game_minutes_batch([
        (alice.id, guild.id, "WoW", 45.0),
        (alice.id, guild.id, "Dota2", 10.0),
        (alice.id, guild.id, "Stellaris", 10.0),
    ])

    service = ElitesService(db)
    _elite_data, user_stats, _wins, _runners, _roles = await service.get_weekly_standings_data(
        guild, alice.id, now=datetime.datetime.now(datetime.UTC)
    )
    assert user_stats["gamer_variety"] == 1
    assert abs(user_stats["gamer_total"] - 65.0) < 0.05


async def test_w5_30_tied_gamer_variety_breaks_tie_by_total_game_minutes(e2e_env, monkeypatch):
    bot, guild, db, _refs = e2e_env
    alice = guild.add_member(111, "alice")
    bob = guild.add_member(222, "bob")

    await db.games.add_game_minutes_batch([
        (alice.id, guild.id, "WoW", 35.0),
        (alice.id, guild.id, "Dota2", 30.0),  # variety=2, total=65
        (bob.id, guild.id, "WoW", 90.0),
        (bob.id, guild.id, "Dota2", 90.0),    # variety=2, total=180
    ])

    service = ElitesService(db)
    elite_data, _u, _w, runner_ups, _r = await service.get_weekly_standings_data(
        guild, alice.id, now=datetime.datetime.now(datetime.UTC)
    )
    assert elite_data["gamer_variety"][0] == bob.id
    assert runner_ups["gamer_variety"][0] == alice.id


async def test_w5_31_deleted_goat_role_recreated_and_granted_on_5th_win(e2e_env, monkeypatch):
    bot, guild, db, _refs = e2e_env
    alice = guild.add_member(111, "alice")
    r_spot = guild.add_role(7030, "SpotiViber", position=2)
    monkeypatch.setattr(
        Config,
        "ELITE_ROLES",
        {
            "spotify": {"role_id": r_spot.id, "name": "SpotiViber", "color": "0x1DB954"},
            "hall_of_fame": {"role_id": 999999, "name": "PixelCity GOAT", "color": "0xFFD700"},
        },
    )

    for idx in range(4):
        await db.elites.log_elite_wins_batch(
            [(alice.id, guild.id, "spotify", datetime.date(2026, 11, 9 + idx * 7))]
        )

    friday = datetime.date(2026, 12, 11)
    async with db.pool.acquire() as conn:
        await conn.execute(
            "INSERT INTO daily_stats (user_id, guild_id, channel_id, date, spotify_minutes) VALUES ($1, $2, 0, $3, 75.0)",
            alice.id,
            guild.id,
            friday,
        )

    service = ElitesService(db)
    await service.run_weekly_elites(guild, now=datetime.datetime(2026, 12, 14, 12, 0, tzinfo=datetime.UTC))

    goat_role = discord.utils.get(guild.roles, name="PixelCity GOAT")
    assert goat_role is not None and goat_role in alice.roles


async def test_w5_32_elites_tab_switch_refreshes_standings_without_pings(e2e_env, monkeypatch):
    bot, guild, db, _refs = e2e_env
    alice = guild.add_member(111, "alice")
    bob = guild.add_member(222, "bob")

    await db.activity.add_spotify_minutes(alice.id, guild.id, 30.0)
    cog = ElitesCog(bot)
    inter1 = FakeInteraction(guild, alice)
    await cog.elites.callback(cog, inter1)

    await db.activity.add_spotify_minutes(bob.id, guild.id, 90.0)
    inter_tab = FakeInteraction(
        guild,
        alice,
        interaction_type=discord.InteractionType.component,
        data={"custom_id": "elites:weekly"},
    )
    await cog.on_interaction(inter_tab)

    edit = inter_tab.edits[0]
    assert edit["allowed_mentions"].to_dict() == discord.AllowedMentions.none().to_dict()
    text = "\n".join(getattr(c, "content", "") for c in _walk_components(edit["view"].children))
    assert "bob" in text.lower()


# ---------------------------------------------------------------------------
# Feature: Reaction & Button Role Panels (33 - 36)
# ---------------------------------------------------------------------------


async def test_w5_33_unresolvable_role_name_in_button_panel_skips_bad_mapping(e2e_env, monkeypatch, caplog):
    bot, guild, _db, refs = e2e_env
    r1 = guild.add_role(7101, "RoleOne", position=2)
    r3 = guild.add_role(7103, "RoleThree", position=2)
    monkeypatch.setattr(
        Config,
        "REACTION_ROLES",
        [
            {
                "identifier": "partial_btn_panel",
                "channel_id": refs["general"].id,
                "mode": "buttons",
                "row_size": 2,
                "mappings": [
                    {"role_id": 0, "role_name": "RoleOne", "label": "One"},
                    {"role_id": 0, "role_name": "MissingRole", "label": "Missing"},
                    {"role_id": 0, "role_name": "RoleThree", "label": "Three"},
                ],
            }
        ],
    )

    cog = ReactionRolesCog(bot)
    await cog.service.init_panels()

    assert len(refs["general"].messages) == 1
    buttons = [c for c in _walk_components(refs["general"].messages[0].view.children) if isinstance(c, discord.ui.Button)]
    assert [b.custom_id for b in buttons] == [f"rr_btn:{r1.id}", f"rr_btn:{r3.id}"]


async def test_w5_34_removing_reaction_after_restart_strips_mapped_role(e2e_env, monkeypatch):
    bot, guild, db, refs = e2e_env
    alice = guild.add_member(111, "alice")
    r_gamer = guild.add_role(7110, "Gamer", position=2)
    await alice.add_roles(r_gamer)

    monkeypatch.setattr(
        Config,
        "REACTION_ROLES",
        [
            {
                "identifier": "restart_rx",
                "channel_id": refs["general"].id,
                "mode": "reactions",
                "mappings": [{"emoji": "🎮", "role_id": r_gamer.id, "label": "Gamer"}],
            }
        ],
    )

    cog1 = ReactionRolesCog(bot)
    await cog1.service.init_panels()
    assert len(refs["general"].messages) == 1
    panel_msg = refs["general"].messages[0]

    # Simulate restart with fresh ReactionRolesCog instance.
    cog2 = ReactionRolesCog(bot)
    await cog2.service.init_panels()
    assert len(refs["general"].messages) == 1  # No duplicate posted.

    await cog2.on_raw_reaction_remove(
        SimpleNamespace(
            guild_id=guild.id,
            channel_id=refs["general"].id,
            user_id=alice.id,
            member=None,
            message_id=panel_msg.id,
            emoji=SimpleNamespace(is_custom_emoji=lambda: False, name="🎮"),
        )
    )
    assert r_gamer not in alice.roles


async def test_w5_35_static_and_animated_custom_emojis_match_by_id(e2e_env, monkeypatch):
    bot, guild, _db, refs = e2e_env
    alice = guild.add_member(111, "alice")
    r_static = guild.add_role(7120, "StaticRole", position=2)
    r_anim = guild.add_role(7121, "AnimRole", position=2)
    e_static = _FakeCustomEmoji(111222, "custom_ok", animated=False)
    e_anim = _FakeCustomEmoji(333444, "party", animated=True)
    guild.emojis = [e_static, e_anim]

    monkeypatch.setattr(
        Config,
        "REACTION_ROLES",
        [
            {
                "identifier": "custom_emoji_panel",
                "channel_id": refs["general"].id,
                "mode": "reactions",
                "mappings": [
                    {"emoji": str(e_static), "role_id": r_static.id, "label": "Static"},
                    {"emoji": str(e_anim), "role_id": r_anim.id, "label": "Anim"},
                ],
            }
        ],
    )

    cog = ReactionRolesCog(bot)
    await cog.service.init_panels()
    panel_msg = refs["general"].messages[0]

    await cog.on_raw_reaction_add(
        SimpleNamespace(
            guild_id=guild.id,
            channel_id=refs["general"].id,
            user_id=alice.id,
            member=alice,
            message_id=panel_msg.id,
            emoji=SimpleNamespace(is_custom_emoji=lambda: True, id=111222, name="custom_ok"),
        )
    )
    await cog.on_raw_reaction_add(
        SimpleNamespace(
            guild_id=guild.id,
            channel_id=refs["general"].id,
            user_id=alice.id,
            member=alice,
            message_id=panel_msg.id,
            emoji=SimpleNamespace(is_custom_emoji=lambda: True, id=333444, name="party"),
        )
    )
    assert r_static in alice.roles and r_anim in alice.roles

    await cog.on_raw_reaction_remove(
        SimpleNamespace(
            guild_id=guild.id,
            channel_id=refs["general"].id,
            user_id=alice.id,
            member=None,
            message_id=panel_msg.id,
            emoji=SimpleNamespace(is_custom_emoji=lambda: True, id=333444, name="party"),
        )
    )
    assert r_static in alice.roles and r_anim not in alice.roles


async def test_w5_36_broken_panel_config_does_not_block_valid_sibling_panel(e2e_env, monkeypatch):
    bot, guild, _db, refs = e2e_env
    r_ok = guild.add_role(7130, "OkRole", position=2)
    monkeypatch.setattr(
        Config,
        "REACTION_ROLES",
        [
            {"identifier": "broken_panel", "mode": "buttons", "mappings": []},  # Missing channel_id
            {
                "identifier": "healthy_panel",
                "channel_id": refs["general"].id,
                "mode": "buttons",
                "mappings": [{"role_id": r_ok.id, "label": "OK"}],
            },
        ],
    )

    cog = ReactionRolesCog(bot)
    await cog.service.init_panels()
    assert len(refs["general"].messages) == 1


# ---------------------------------------------------------------------------
# Feature Notifications - Welcome, Leave & Boost (37 - 39)
# ---------------------------------------------------------------------------


async def test_w5_37_html_avatar_bytes_and_missing_local_bg_still_send_valid_welcome_png(e2e_env, monkeypatch):
    bot, guild, _db, refs = e2e_env
    alice = guild.add_member(111, "alice")
    monkeypatch.setattr(
        Config,
        "WELCOME",
        {**Config.WELCOME, "images": ["assets/images/does_not_exist_999.png"]},
    )

    async def html_avatar(_url, session=None, use_cache=True):
        return b"<html><body>502 Bad Gateway</body></html>"

    monkeypatch.setattr("iris.services.card_assets.fetch_image", html_avatar)
    cog = EventsCog(bot)
    await cog.on_member_join(alice)

    assert len(refs["welcome"].messages) == 1
    msg = refs["welcome"].messages[0]
    assert len(msg.files) == 1
    assert msg.files[0].fp.getvalue()[:8] == b"\x89PNG\r\n\x1a\n"


async def test_w5_38_regular_boost_chatter_ignored_while_tier_up_system_msg_triggers(e2e_env):
    bot, guild, _db, refs = e2e_env
    alice = guild.add_member(111, "alice")
    guild.premium_tier = 2
    guild.premium_subscription_count = 7
    cog = BoostCog(bot)

    await cog.on_message(
        FakeMessage(93001, refs["general"], alice, content="I just boosted my FPS!", msg_type=discord.MessageType.default)
    )
    assert len(refs["boost"].messages) == 0

    await cog.on_message(
        FakeMessage(
            93002,
            refs["general"],
            alice,
            content="",
            msg_type=discord.MessageType.premium_guild_tier_2,
        )
    )
    assert len(refs["boost"].messages) == 1
    assert refs["boost"].messages[0].files[0].fp.getvalue()[:8] == b"\x89PNG\r\n\x1a\n"


async def test_w5_39_embed_leave_notification_excludes_bots_from_member_count(e2e_env, monkeypatch):
    bot, guild, _db, refs = e2e_env
    for i in range(4):
        guild.add_member(110 + i, f"human_{i}")
    guild.add_member(888, "helper_bot", bot=True)
    departing = guild.add_member(199, "departing_user")

    monkeypatch.setattr(
        Config,
        "LEAVE",
        {
            "enabled": True,
            "mode": "embed",
            "channel_id": refs["welcome"].id,
            "title": "Left",
            "description": "{user.name} left ({member_count} left)",
            "thumbnail": "{user.avatar}",
            "footer_text": "Guild members: {member_count}",
            "footer_icon": "{guild.icon}",
            "color": "0xED4245",
        },
    )

    # Discord removes member from guild.members before dispatching on_member_remove.
    guild.members.remove(departing)
    cog = EventsCog(bot)
    await cog.on_member_remove(departing)

    assert len(refs["welcome"].messages) == 1
    embed = refs["welcome"].messages[0].embeds[0]
    assert "(4 left)" in (embed.description or "")
    assert embed.thumbnail.url == departing.display_avatar.url


# ---------------------------------------------------------------------------
# Feature: Audit Logging, Archive Sync & Resilience (40 - 44)
# ---------------------------------------------------------------------------


async def test_w5_40_buffered_message_edited_then_deleted_recovers_edited_content(e2e_env):
    bot, guild, _db, refs = e2e_env
    alice = guild.add_member(111, "alice")
    archive_cog = ArchiveCog(bot)
    bot.cogs["ArchiveCog"] = archive_cog
    log_cog = LoggingCog(bot)

    await archive_cog.cog_load()
    try:
        msg = FakeMessage(94001, refs["general"], alice, content="typo")
        await archive_cog.on_message(msg)
        assert len(bot.archive.pending_messages) == 1

        edit_payload = SimpleNamespace(
            guild_id=guild.id,
            channel_id=refs["general"].id,
            message_id=msg.id,
            cached_message=None,
            data={"content": "fixed text", "author": {"id": str(alice.id), "bot": False}},
        )
        await archive_cog.on_raw_message_edit(edit_payload)
        await log_cog.on_raw_message_delete(
            SimpleNamespace(guild_id=guild.id, channel_id=refs["general"].id, message_id=msg.id, cached_message=None)
        )

        assert len(refs["logs"].messages) == 1
        assert _log_card_texts(refs["logs"].messages[0])[1].endswith("\nfixed text")
    finally:
        await archive_cog.cog_unload()


async def test_w5_41_edit_while_message_edit_log_disabled_still_updates_archive_for_delete(e2e_env, monkeypatch):
    bot, guild, db, refs = e2e_env
    alice = guild.add_member(111, "alice")
    await db.archive.insert_message(
        94101, guild.id, refs["general"].id, alice.id, alice.name, False, "original", "", datetime.datetime.now(datetime.UTC)
    )

    archive_cog = ArchiveCog(bot)
    bot.cogs["ArchiveCog"] = archive_cog
    log_cog = LoggingCog(bot)

    monkeypatch.setitem(Config.LOGGING["events"], "message_edit", {"enabled": False, "channel_id": None})
    await archive_cog.on_raw_message_edit(
        SimpleNamespace(
            guild_id=guild.id,
            channel_id=refs["general"].id,
            message_id=94101,
            cached_message=None,
            data={"content": "updated", "author": {"id": str(alice.id), "bot": False}},
        )
    )
    await log_cog.on_raw_message_delete(
        SimpleNamespace(guild_id=guild.id, channel_id=refs["general"].id, message_id=94101, cached_message=None)
    )

    assert len(refs["logs"].messages) == 1
    assert _log_card_texts(refs["logs"].messages[0])[1].endswith("\nupdated")


async def test_w5_42_channel_topic_only_change_ignored_while_rename_logs_moderator(e2e_env):
    bot, guild, _db, refs = e2e_env
    mod = guild.add_member(777, "mod")
    log_cog = LoggingCog(bot)

    before = SimpleNamespace(id=refs["general"].id, guild=guild, name="general", mention="#general", category=None, slowmode_delay=0)
    same_name = SimpleNamespace(id=refs["general"].id, guild=guild, name="general", mention="#general", category=None, slowmode_delay=10)
    await log_cog.on_guild_channel_update(before, same_name)
    assert len(refs["logs"].messages) == 0

    guild.audit_entries.append(
        SimpleNamespace(
            action=discord.AuditLogAction.channel_update,
            target=SimpleNamespace(id=refs["general"].id),
            user=mod,
            created_at=datetime.datetime.now(datetime.UTC),
        )
    )
    renamed = SimpleNamespace(id=refs["general"].id, guild=guild, name="lobby", mention="#lobby", category=None, slowmode_delay=10)
    await log_cog.on_guild_channel_update(same_name, renamed)
    assert len(refs["logs"].messages) == 1
    assert "@mod" in _log_card_texts(refs["logs"].messages[0])[0]


async def test_w5_43_nick_set_and_clear_logged_while_same_channel_mute_emits_no_voice_switch(e2e_env):
    bot, guild, _db, refs = e2e_env
    alice = guild.add_member(111, "alice")
    log_cog = LoggingCog(bot)

    s0 = SimpleNamespace(id=alice.id, name=alice.name, mention=alice.mention, display_avatar=alice.display_avatar, bot=False, guild=guild, nick=None, roles=alice.roles)
    s1 = SimpleNamespace(id=alice.id, name=alice.name, mention=alice.mention, display_avatar=alice.display_avatar, bot=False, guild=guild, nick="Pro", roles=alice.roles)
    s2 = SimpleNamespace(id=alice.id, name=alice.name, mention=alice.mention, display_avatar=alice.display_avatar, bot=False, guild=guild, nick=None, roles=alice.roles)

    await log_cog.on_member_update(s0, s1)
    await log_cog.on_member_update(s1, s2)
    assert len(refs["logs"].messages) == 2

    b_v, a_v = move_member_voice(alice, refs["voice1"], self_mute=False)
    await log_cog.on_voice_state_update(alice, b_v, a_v)
    b_m, a_m = move_member_voice(alice, refs["voice1"], self_mute=True)
    await log_cog.on_voice_state_update(alice, b_m, a_m)
    assert len(refs["logs"].messages) == 3  # Only voice_join, no voice_switch on mute.


async def test_w5_44_transient_db_outage_does_not_kill_activity_or_archive_flush_loops(e2e_env, monkeypatch):
    bot, guild, db, refs = e2e_env
    alice = guild.add_member(111, "alice")
    events_cog = EventsCog(bot)
    archive_cog = ArchiveCog(bot)
    await events_cog.cog_load()
    await archive_cog.cog_load()
    try:
        orig_act_flush = db.activity.flush_activity_batch
        orig_arch_insert = db.archive.insert_messages_batch

        async def fail_act(*_args, **_kwargs):
            raise RuntimeError("transient activity DB outage")

        async def fail_arch(*_args, **_kwargs):
            raise RuntimeError("transient archive DB outage")

        monkeypatch.setattr(db.activity, "flush_activity_batch", fail_act)
        monkeypatch.setattr(db.archive, "insert_messages_batch", fail_arch)

        m1 = FakeMessage(94401, refs["general"], alice, content="msg 1")
        await events_cog.on_message(m1)
        await archive_cog.on_message(m1)

        await events_cog.flush_activity_loop.coro(events_cog)
        await archive_cog.flush_archive_loop.coro(archive_cog)

        # Loops survived outage and buffered data is preserved for recovery.
        monkeypatch.setattr(db.activity, "flush_activity_batch", orig_act_flush)
        monkeypatch.setattr(db.archive, "insert_messages_batch", orig_arch_insert)

        await events_cog.flush_activity_loop.coro(events_cog)
        await archive_cog.flush_archive_loop.coro(archive_cog)

        row = await db.activity.get_user_data(alice.id, guild.id)
        arch = await db.archive.get_message(94401)
        assert row is not None and row["message_count"] == 1
        assert arch is not None and arch["content"] == "msg 1"
    finally:
        await events_cog.cog_unload()
        await archive_cog.cog_unload()
