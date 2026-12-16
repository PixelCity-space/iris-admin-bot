"""Wave 8 Adversarial E2E Scenarios (01 - 19): Rendering, Inactivity, Role Sync, Stats & Elites."""

import datetime
import io
import json
import shutil
from types import SimpleNamespace
from typing import Any

import asyncpg
import discord
from PIL import Image

from iris.config import Config, Messages
from iris.discord.cogs.analytics import AnalyticsCog
from iris.discord.cogs.elites import ElitesCog
from iris.discord.cogs.events import EventsCog
from iris.discord.cogs.stats import StatsCog
from iris.discord.role_provisioning import sync_managed_system_roles
from iris.discord.role_sync import safe_edit_member_roles
from iris.rendering import charts
from iris.services import card_assets
from tests.e2e.fakes import FakeInteraction, FakeMessage, move_member_voice


def _walk_components(items):
    out = []
    for item in items:
        out.append(item)
        children = getattr(item, "children", None)
        if children:
            out.extend(_walk_components(children))
    return out


def _make_png_bytes(color=(30, 120, 200, 255), size=(64, 64)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGBA", size, color).save(buf, format="PNG")
    return buf.getvalue()


def _http_500():
    return discord.HTTPException(SimpleNamespace(status=500, reason="Internal Server Error"), "boom")


def _prepare_temp_configs(tmp_path, guild_id: int) -> None:
    shutil.copytree(Config.CONFIG_DIR, tmp_path, dirs_exist_ok=True)
    bot_path = tmp_path / "bot.json"
    bot_data = json.loads(bot_path.read_text(encoding="utf-8"))
    bot_data["channels"]["guild_id"] = guild_id
    bot_data["roles"]["stage_1_id"] = 3001
    bot_data["roles"]["stage_2_id"] = 3002
    bot_data["roles"]["basic_member_role_id"] = 3003
    bot_path.write_text(json.dumps(bot_data, ensure_ascii=False), encoding="utf-8")


# ---------------------------------------------------------------------------
# Feature 1: Image card and analytics chart rendering (01 - 05)
# ---------------------------------------------------------------------------


async def test_w8_01_welcome_card_ultrawide_banner_and_zero_overlay_opacity(e2e_env, monkeypatch):
    bot, guild, _db, refs = e2e_env
    alice = guild.add_member(111, "alice")
    banner_png = _make_png_bytes(color=(220, 40, 80, 255), size=(3000, 200))
    avatar_png = _make_png_bytes(color=(40, 220, 80, 255), size=(128, 128))

    monkeypatch.setattr(Config, "WELCOME", {
        **Config.WELCOME,
        "overlay_opacity": 0,
        "images": ["https://cdn.example.com/ultrawide_banner_w8.png"],
    })

    async def fake_fetch(url, session=None, use_cache=True):
        return banner_png if "ultrawide_banner_w8" in url else avatar_png

    monkeypatch.setattr(card_assets, "fetch_image", fake_fetch)
    cog = EventsCog(bot)
    await cog.on_member_join(alice)

    assert len(refs["welcome"].messages) == 1
    sent_file = refs["welcome"].messages[0].files[0]
    img = Image.open(sent_file.fp)
    assert img.size == (Config.WELCOME["card_width"], Config.WELCOME["card_height"])


async def test_w8_02_compact_welcome_card_truncates_45_char_name_via_binary_search(e2e_env, monkeypatch):
    bot, guild, _db, refs = e2e_env
    long_name = "SuperLongUsernameThatMustTruncateInsideCard45"
    alice = guild.add_member(111, long_name, display_name=long_name)
    avatar_png = _make_png_bytes(size=(128, 128))

    monkeypatch.setattr(Config, "WELCOME", {
        **Config.WELCOME,
        "card_width": 500,
        "card_height": 220,
        "avatar_size": 100,
        "font_size_main": 64,
        "font_size_sub": 24,
        "images": ["0c0d10"],
    })

    async def fake_fetch(url, session=None, use_cache=True):
        return avatar_png

    monkeypatch.setattr(card_assets, "fetch_image", fake_fetch)
    cog = EventsCog(bot)
    await cog.on_member_join(alice)

    assert len(refs["welcome"].messages) == 1
    img = Image.open(refs["welcome"].messages[0].files[0].fp)
    assert img.size == (500, 220)


async def test_w8_03_voice_analysis_chart_separates_channels_with_identical_names(e2e_env, monkeypatch):
    bot, guild, db, refs = e2e_env
    ch_a = guild.add_channel(2101, "general", channel_type=discord.ChannelType.voice)
    ch_b = guild.add_channel(2102, "general", channel_type=discord.ChannelType.voice)
    alice = guild.add_member(111, "alice")

    now = datetime.datetime(2026, 6, 1, 12, 0, tzinfo=datetime.UTC)
    monkeypatch.setattr("iris.db.repositories.voice.utc_now", lambda: now)
    monkeypatch.setattr("iris.db.repositories.voice.utc_today", lambda: now.date())
    monkeypatch.setattr("iris.db.repositories.analytics.utc_now", lambda: now)
    monkeypatch.setattr("iris.db.repositories.analytics.utc_today", lambda: now.date())

    await db.voice.start_voice_session(alice.id, guild.id, ch_a.id, now - datetime.timedelta(minutes=120), 2.0, False, None)
    await db.voice.finalize_voice_session_tx(alice.id, guild.id, ch_a.id, now, 2.0, False, None, True)
    await db.voice.start_voice_session(alice.id, guild.id, ch_b.id, now - datetime.timedelta(minutes=30), 2.0, False, None)
    await db.voice.finalize_voice_session_tx(alice.id, guild.id, ch_b.id, now, 2.0, False, None, True)

    captured: dict[str, Any] = {}
    orig_fig_to_bytes = charts._figure_to_bytes

    def spy_fig_to_bytes(fig, *args, **kwargs):
        ax = fig.axes[0]
        captured["y_positions"] = sorted({round(p.get_y(), 3) for p in ax.patches})
        captured["tick_count"] = len(ax.get_yticklabels())
        return orig_fig_to_bytes(fig, *args, **kwargs)

    monkeypatch.setattr(charts, "_figure_to_bytes", spy_fig_to_bytes)
    charts._CHART_CACHE.clear()

    cog = AnalyticsCog(bot)
    inter = FakeInteraction(guild, alice)
    await cog.server_analysis.callback(cog, inter, type="voice", timeframe="7")
    assert inter.replies[0]["file"] is not None
    assert len(captured["y_positions"]) == 2, (
        f"Two distinct channels named '#general' collapsed onto the same bar y-position: {captured}"
    )


async def test_w8_04_dedication_chart_separates_members_with_identical_display_names(e2e_env, monkeypatch):
    bot, guild, db, refs = e2e_env
    alex1 = guild.add_member(111, "alex_one", display_name="Alex")
    alex2 = guild.add_member(222, "alex_two", display_name="Alex")

    now = datetime.datetime(2026, 6, 1, 12, 0, tzinfo=datetime.UTC)
    monkeypatch.setattr("iris.db.repositories.voice.utc_now", lambda: now)
    monkeypatch.setattr("iris.db.repositories.voice.utc_today", lambda: now.date())
    monkeypatch.setattr("iris.db.repositories.analytics.utc_now", lambda: now)
    monkeypatch.setattr("iris.db.repositories.analytics.utc_today", lambda: now.date())

    await db.voice.start_voice_session(alex1.id, guild.id, refs["voice1"].id, now - datetime.timedelta(minutes=90), 2.0, False, None)
    await db.voice.finalize_voice_session_tx(alex1.id, guild.id, refs["voice1"].id, now, 2.0, False, None, True)
    await db.voice.start_voice_session(alex2.id, guild.id, refs["voice1"].id, now - datetime.timedelta(minutes=15), 2.0, False, None)
    await db.voice.finalize_voice_session_tx(alex2.id, guild.id, refs["voice1"].id, now, 2.0, False, None, True)

    captured: dict[str, Any] = {}
    orig_fig_to_bytes = charts._figure_to_bytes

    def spy_fig_to_bytes(fig, *args, **kwargs):
        ax = fig.axes[0]
        captured["y_positions"] = sorted({round(p.get_y(), 3) for p in ax.patches})
        return orig_fig_to_bytes(fig, *args, **kwargs)

    monkeypatch.setattr(charts, "_figure_to_bytes", spy_fig_to_bytes)
    charts._CHART_CACHE.clear()

    cog = AnalyticsCog(bot)
    inter = FakeInteraction(guild, alex1)
    await cog.server_analysis.callback(cog, inter, type="dedication", timeframe="30")
    assert inter.replies[0]["file"] is not None
    assert len(captured["y_positions"]) == 2, (
        f"Two distinct users named 'Alex' collapsed onto the same bar y-position: {captured}"
    )


async def test_w8_05_chart_cache_does_not_serve_stale_hungarian_labels_after_english_reload(e2e_env, tmp_path, monkeypatch):
    bot, guild, db, refs = e2e_env
    alice = guild.add_member(111, "alice")
    await db.activity.record_message_activity(alice.id, guild.id, refs["general"].id, points=25.0)
    _prepare_temp_configs(tmp_path, guild.id)

    snap = Config._snapshot_domain_attrs()
    orig_dir = Config.CONFIG_DIR
    orig_lang = Config.LANGUAGE
    charts._CHART_CACHE.clear()
    try:
        monkeypatch.setattr(Config, "CONFIG_DIR", str(tmp_path))
        monkeypatch.setattr(Config, "TOKEN", "test-token")
        monkeypatch.setattr(Config, "DATABASE_URL", "postgresql://test/test")

        bot_path = tmp_path / "bot.json"
        bot_data = json.loads(bot_path.read_text(encoding="utf-8"))
        bot_data["ui"]["language"] = "hu"
        bot_path.write_text(json.dumps(bot_data, ensure_ascii=False), encoding="utf-8")
        Config.reload()
        Messages.load_language("hu")

        stats_cog = StatsCog(bot)
        inter_hu = FakeInteraction(guild, alice)
        await stats_cog.me.callback(stats_cog, inter_hu)
        hu_bytes = inter_hu.replies[0]["file"].fp.getvalue()

        bot_data["ui"]["language"] = "en"
        bot_path.write_text(json.dumps(bot_data, ensure_ascii=False), encoding="utf-8")
        Config.reload()
        Messages.load_language("en")

        inter_en = FakeInteraction(guild, alice)
        await stats_cog.me.callback(stats_cog, inter_en)
        en_bytes = inter_en.replies[0]["file"].fp.getvalue()

        assert hu_bytes != en_bytes
    finally:
        Config.CONFIG_DIR = orig_dir
        for k, v in snap.items():
            setattr(Config, k, v)
        Messages.load_language(orig_lang)


# ---------------------------------------------------------------------------
# Feature 2: Role sync, hierarchy preflight, and inactivity recovery (06 - 10)
# ---------------------------------------------------------------------------


async def test_w8_06_managed_role_blocked_by_preflight_without_calling_discord_rest(e2e_env, monkeypatch):
    bot, guild, db, refs = e2e_env
    managed_s1 = guild.add_role(3901, "Managed Booster", position=2)
    managed_s1.managed = True
    monkeypatch.setattr(Config, "STAGE_1_ROLE_ID", managed_s1.id)

    alice = guild.add_member(111, "alice")
    bob = guild.add_member(222, "bob")

    rest_calls = {"count": 0}
    orig_add = alice.add_roles

    async def spy_add(*roles):
        rest_calls["count"] += 1
        return await orig_add(*roles)

    monkeypatch.setattr(alice, "add_roles", spy_add)
    ok = await safe_edit_member_roles(alice, add=(managed_s1,), role_label="Stage 1 role")
    assert ok is False
    assert rest_calls["count"] == 0

    # Sweep with a managed Stage 1 role continues safely without crashing.
    old_ts = datetime.datetime.now(datetime.UTC) - datetime.timedelta(days=20)
    monkeypatch.setattr("iris.db.repositories.activity.utc_now", lambda: old_ts)
    await db.activity.update_activity(bob.id, guild.id)
    monkeypatch.setattr("iris.db.repositories.activity.utc_now", lambda: datetime.datetime.now(datetime.UTC))
    await bot.inactivity.run_inactivity_check([guild])
    assert managed_s1 not in bob.roles


async def test_w8_07_double_http_failure_during_stage_transition_and_rollback_does_not_set_returned_at(e2e_env, monkeypatch):
    bot, guild, db, refs = e2e_env
    alice = guild.add_member(111, "alice", roles=[guild.default_role, refs["r_s1"]])
    await db.activity.update_activity(alice.id, guild.id)

    async def fail_add(*roles):
        raise _http_500()

    monkeypatch.setattr(alice, "add_roles", fail_add)
    cog = EventsCog(bot)
    await cog.on_message(FakeMessage(8001, refs["general"], alice, content="returning during discord 500"))

    assert await db.activity.get_returned_at(alice.id, guild.id) is None


async def test_w8_08_disabled_role_sync_leaves_manually_renamed_role_untouched(e2e_env, monkeypatch):
    bot, guild, _db, refs = e2e_env
    refs["r_s1"].name = "Hibernated"
    monkeypatch.setattr(Config, "ROLE_SYNC", {
        "stage_1": {"enabled": False, "name": "Inactive", "color": "0x4B5563"},
    })

    await sync_managed_system_roles(guild)
    assert refs["r_s1"].name == "Hibernated"


async def test_w8_09_member_holding_both_stage1_and_stage2_past_threshold_clears_orphan_stage2(e2e_env, monkeypatch):
    bot, guild, db, refs = e2e_env
    bob = guild.add_member(222, "bob", roles=[guild.default_role, refs["r_s1"], refs["r_s2"]])

    old_ts = datetime.datetime(2026, 5, 1, 12, 0, tzinfo=datetime.UTC)
    now_ts = old_ts + datetime.timedelta(days=20)
    monkeypatch.setattr("iris.db.repositories.activity.utc_now", lambda: old_ts)
    await db.activity.update_activity(bob.id, guild.id)
    await db.activity.set_returned_at(bob.id, guild.id, old_ts)

    monkeypatch.setattr("iris.db.repositories.activity.utc_now", lambda: now_ts)
    monkeypatch.setattr("iris.services.inactivity.utc_now", lambda: now_ts)
    await bot.inactivity.run_inactivity_check([guild])

    assert refs["r_s1"] in bob.roles
    assert refs["r_s2"] not in bob.roles, "Orphan Stage 2 role was left on member who already has Stage 1"
    assert await db.activity.get_returned_at(bob.id, guild.id) is None


async def test_w8_10_stage2_via_reaction_clears_on_peer_voice_join_after_61_seconds(e2e_env, monkeypatch):
    bot, guild, db, refs = e2e_env
    alice = guild.add_member(111, "alice", roles=[guild.default_role, refs["r_s1"]])
    bob = guild.add_member(222, "bob")
    post = FakeMessage(8002, refs["general"], bob, content="welcome back thread")
    refs["general"].messages.append(post)

    t = {"now": datetime.datetime(2026, 6, 1, 12, 0, 0, tzinfo=datetime.UTC)}
    monkeypatch.setattr("iris.services.activity.utc_now", lambda: t["now"])
    monkeypatch.setattr("iris.services.inactivity.utc_now", lambda: t["now"])
    monkeypatch.setattr("iris.services.voice_tracker.utc_now", lambda: t["now"])

    cog = EventsCog(bot)
    await cog.on_raw_reaction_add(
        SimpleNamespace(
            guild_id=guild.id,
            channel_id=refs["general"].id,
            user_id=alice.id,
            member=alice,
            message_id=post.id,
            emoji="👋",
        )
    )
    assert refs["r_s1"] not in alice.roles and refs["r_s2"] in alice.roles
    assert await db.activity.get_returned_at(alice.id, guild.id) is not None

    t["now"] += datetime.timedelta(seconds=61)
    move_member_voice(bob, refs["voice1"])
    b, a = move_member_voice(alice, refs["voice1"])
    await cog.on_voice_state_update(alice, b, a)

    assert refs["r_s2"] not in alice.roles
    assert await db.activity.get_returned_at(alice.id, guild.id) is None


# ---------------------------------------------------------------------------
# Feature 3: Profile stats, rank consistency, and resilient /me queries (11 - 14)
# ---------------------------------------------------------------------------


async def test_w8_11_future_joined_at_clock_skew_does_not_crash_or_show_negative_tenure(e2e_env, monkeypatch):
    bot, guild, db, refs = e2e_env
    future_join = datetime.datetime(2026, 6, 5, 12, 0, tzinfo=datetime.UTC)
    now = datetime.datetime(2026, 6, 4, 12, 0, tzinfo=datetime.UTC)
    alice = guild.add_member(111, "alice", joined_at=future_join)

    monkeypatch.setattr("iris.db.repositories.activity.utc_now", lambda: now)
    monkeypatch.setattr("iris.db.repositories.activity.utc_today", lambda: now.date())
    monkeypatch.setattr("iris.discord.cogs.stats.utc_now", lambda: now)
    monkeypatch.setattr("iris.services.stats.utc_now", lambda: now)
    await db.activity.record_message_activity(alice.id, guild.id, refs["general"].id, points=30.0, joined_at=future_join)

    stats_cog = StatsCog(bot)
    inter = FakeInteraction(guild, alice)
    await stats_cog.me.callback(stats_cog, inter)

    me_text = "\n".join(getattr(c, "content", "") for c in _walk_components(inter.replies[0]["view"].children))
    assert "30.00" in me_text
    assert "-1" not in me_text, f"Negative tenure_days leaked into /me profile card: {me_text}"


async def test_w8_12_departed_voice_partner_and_reaction_target_render_safely_in_me(e2e_env):
    bot, guild, db, refs = e2e_env
    alice = guild.add_member(111, "alice")
    bob = guild.add_member(222, "bob")

    now = datetime.datetime.now(datetime.UTC)
    await db.activity.record_message_activity(alice.id, guild.id, refs["general"].id, points=20.0)
    await db.activity.log_reaction_interaction(alice.id, bob.id, guild.id, refs["general"].id, 8010, "❤️")
    async with db.pool.acquire() as conn:
        await conn.execute(
            "INSERT INTO voice_overlaps (user_id1, user_id2, guild_id, date, overlap_minutes) VALUES ($1, $2, $3, $4, $5)",
            alice.id, bob.id, guild.id, now.date(), 60.0,
        )
    guild.members.remove(bob)

    stats_cog = StatsCog(bot)
    inter = FakeInteraction(guild, alice)
    await stats_cog.me.callback(stats_cog, inter)
    me_text = "\n".join(getattr(c, "content", "") for c in _walk_components(inter.replies[0]["view"].children))
    assert f"<@{bob.id}>" in me_text


async def test_w8_13_transient_db_failure_during_me_flush_preserves_buffer_and_replies_safely(e2e_env, monkeypatch):
    bot, guild, db, refs = e2e_env
    alice = guild.add_member(111, "alice")
    await db.activity.record_message_activity(alice.id, guild.id, refs["general"].id, points=10.0)

    bot.activity_tracker.buffer.enabled = True
    try:
        events_cog = EventsCog(bot)
        await events_cog.on_message(FakeMessage(8011, refs["general"], alice, content="buffered before outage"))
        assert bot.activity_tracker.buffer.has_pending_for_user(alice.id, guild.id)

        async def fail_batch(*_args, **_kwargs):
            raise asyncpg.PostgresConnectionError("db down")

        monkeypatch.setattr(db.activity, "flush_activity_batch", fail_batch)
        stats_cog = StatsCog(bot)
        inter = FakeInteraction(guild, alice)
        await stats_cog.me.callback(stats_cog, inter)

        assert bot.activity_tracker.buffer.has_pending_for_user(alice.id, guild.id)
        assert len(inter.replies) == 1
    finally:
        bot.activity_tracker.buffer.enabled = False


async def test_w8_14_zero_point_spotify_user_is_unranked_consistently_with_top(e2e_env):
    bot, guild, db, refs = e2e_env
    alice = guild.add_member(111, "alice")
    bob = guild.add_member(222, "bob")
    charlie = guild.add_member(333, "charlie")

    await db.activity.record_message_activity(alice.id, guild.id, refs["general"].id, points=50.0)
    await db.activity.update_activity(bob.id, guild.id)  # 0.0 points
    await db.activity.add_spotify_minutes(charlie.id, guild.id, 120.0)  # 0.0 points

    stats_cog = StatsCog(bot)
    inter_top = FakeInteraction(guild, charlie)
    await stats_cog.top.callback(stats_cog, inter_top, timeframe="alltime")
    top_text = "\n".join(getattr(c, "content", "") for c in _walk_components(inter_top.replies[0]["view"].children))
    assert charlie.mention not in top_text and bob.mention not in top_text

    inter_me = FakeInteraction(guild, charlie)
    await stats_cog.me.callback(stats_cog, inter_me)
    me_text = "\n".join(getattr(c, "content", "") for c in _walk_components(inter_me.replies[0]["view"].children))
    assert "120" in me_text
    assert Messages.PROFILE_UNRANKED in me_text, (
        f"Zero-point user excluded from /top should be '{Messages.PROFILE_UNRANKED}', got: {me_text}"
    )


# ---------------------------------------------------------------------------
# Feature 4: Weekly Elites edge transitions and Hall of Fame thresholds (15 - 19)
# ---------------------------------------------------------------------------


async def test_w8_15_lowering_elite_win_threshold_reflects_icon_status_for_existing_winners(e2e_env, monkeypatch):
    bot, guild, db, refs = e2e_env
    alice = guild.add_member(111, "alice")
    for i in range(4):
        await db.elites.log_elite_wins_batch([(alice.id, guild.id, "spotify", datetime.date(2026, 5, 4 + i * 7))])

    monkeypatch.setattr(Config, "ELITE_WIN_THRESHOLD", 3)
    elites_cog = ElitesCog(bot)
    inter = FakeInteraction(guild, alice)
    await elites_cog.elites.callback(elites_cog, inter)
    weekly_txt = "\n".join(getattr(c, "content", "") for c in _walk_components(inter.replies[0]["view"].children))
    assert Messages.ELITE_LOG_GOAT_DONE.format(wins=4) in weekly_txt

    inter_tab = FakeInteraction(guild, alice, interaction_type=discord.InteractionType.component, data={"custom_id": "elites:leaderboard"})
    await elites_cog.on_interaction(inter_tab)
    lb_txt = "\n".join(getattr(c, "content", "") for c in _walk_components(inter_tab.edits[0]["view"].children))
    assert Messages.ELITE_LOG_GOAT_DONE.format(wins=4) in lb_txt


async def test_w8_16_multi_category_winner_retains_one_role_and_loses_other_on_monday(e2e_env, monkeypatch):
    bot, guild, db, refs = e2e_env
    alice = guild.add_member(111, "alice")
    bob = guild.add_member(222, "bob")
    r_spot = guild.add_role(4011, "Spotify King")
    r_mem = guild.add_role(4012, "Meme Lord")
    await alice.add_roles(r_spot, r_mem)

    monkeypatch.setattr(Config, "ELITE_ROLES", {
        "spotify": {"name": "Spotify King", "color": "0x1DB954", "role_id": r_spot.id, "enabled": True},
        "godgamer": {"name": "Godgamer", "color": "0x9B59B6", "role_id": 0, "enabled": False},
        "variety": {"name": "Variety King", "color": "0x3498DB", "role_id": 0, "enabled": False},
        "streamer": {"name": "Streamer", "color": "0x9146FF", "role_id": 0, "enabled": False},
        "media": {"name": "Meme Lord", "color": "0xF1C40F", "role_id": r_mem.id, "enabled": True},
        "hall_of_fame": {"name": "GOAT", "color": "0xE74C3C", "role_id": 0, "enabled": False},
    })

    prev_mon = datetime.date(2026, 6, 1)
    await db.elites.log_elite_wins_batch([
        (alice.id, guild.id, "spotify", prev_mon),
        (alice.id, guild.id, "media", prev_mon),
    ])

    sun = datetime.datetime(2026, 6, 7, 16, 0, tzinfo=datetime.UTC)
    monkeypatch.setattr("iris.db.repositories.activity.utc_now", lambda: sun)
    monkeypatch.setattr("iris.db.repositories.activity.utc_today", lambda: sun.date())
    await db.activity.add_spotify_minutes(alice.id, guild.id, 90.0)
    await db.activity.record_message_activity(bob.id, guild.id, refs["general"].id, points=5.0, has_media=True)

    elites_cog = ElitesCog(bot)
    await elites_cog.service.run_weekly_elites(guild, now=datetime.datetime(2026, 6, 8, 1, 0, tzinfo=datetime.UTC))

    assert r_spot in alice.roles
    assert r_mem not in alice.roles
    assert r_mem in bob.roles


async def test_w8_17_newly_enabled_elite_category_without_role_renders_bold_label_on_elites(e2e_env, monkeypatch):
    bot, guild, db, refs = e2e_env
    alice = guild.add_member(111, "alice")
    monkeypatch.setattr(Config, "ELITE_ROLES", {
        "spotify": {"name": "Soundtrack", "color": "0x1DB954", "role_id": 0, "enabled": True},
        "godgamer": {"name": "Godgamer", "color": "0x9B59B6", "role_id": 0, "enabled": False},
        "variety": {"name": "Variety", "color": "0x3498DB", "role_id": 0, "enabled": False},
        "streamer": {"name": "Streamer", "color": "0x9146FF", "role_id": 0, "enabled": False},
        "media": {"name": "Dealer", "color": "0xF1C40F", "role_id": 0, "enabled": False},
        "hall_of_fame": {"name": "GOAT", "color": "0xE74C3C", "role_id": 0, "enabled": False},
    })

    wed = datetime.datetime(2026, 6, 3, 14, 0, tzinfo=datetime.UTC)
    monkeypatch.setattr("iris.db.repositories.activity.utc_now", lambda: wed)
    monkeypatch.setattr("iris.db.repositories.activity.utc_today", lambda: wed.date())
    monkeypatch.setattr("iris.discord.cogs.elites.utc_now", lambda: wed)
    monkeypatch.setattr("iris.services.elites.utc_now", lambda: wed)
    monkeypatch.setattr("iris.ui.spotlight.utc_now", lambda: wed)
    await db.activity.add_spotify_minutes(alice.id, guild.id, 60.0)

    elites_cog = ElitesCog(bot)
    inter = FakeInteraction(guild, alice)
    await elites_cog.elites.callback(elites_cog, inter)
    txt = "\n".join(getattr(c, "content", "") for c in _walk_components(inter.replies[0]["view"].children))
    assert "<@&0>" not in txt
    assert "alice" in txt


async def test_w8_18_icon_ranking_caps_at_top_10_when_12_members_have_wins(e2e_env):
    bot, guild, db, _refs = e2e_env
    records = []
    for i in range(12):
        m = guild.add_member(700 + i, f"winner_{i}")
        for w in range(12 - i):
            records.append((m.id, guild.id, "media", datetime.date(2026, 1, 5) + datetime.timedelta(weeks=w)))
    await db.elites.log_elite_wins_batch(records)

    elites_cog = ElitesCog(bot)
    inter = FakeInteraction(guild, guild.get_member(700), interaction_type=discord.InteractionType.component, data={"custom_id": "elites:leaderboard"})
    await elites_cog.on_interaction(inter)
    txt = "\n".join(getattr(c, "content", "") for c in _walk_components(inter.edits[0]["view"].children))
    assert "winner_0" in txt
    assert "winner_9" in txt
    assert "winner_10" not in txt
    assert "winner_11" not in txt


async def test_w8_19_variety_min_minutes_zero_counts_valid_short_sessions_but_drops_sub_6s_blip(e2e_env, monkeypatch):
    bot, guild, db, _refs = e2e_env
    alice = guild.add_member(111, "alice")
    monkeypatch.setattr(Config, "VARIETY_MIN_MINUTES", 0)

    t = {"now": datetime.datetime(2026, 6, 3, 12, 0, 0, tzinfo=datetime.UTC)}
    monkeypatch.setattr("iris.services.game_tracker.utc_now", lambda: t["now"])
    monkeypatch.setattr("iris.db.repositories.games.utc_now", lambda: t["now"])
    monkeypatch.setattr("iris.db.repositories.games.utc_today", lambda: t["now"].date())

    cog = EventsCog(bot)
    for gname, secs in [("GameA", 120), ("GameB", 300), ("GameC", 4)]:
        b = SimpleNamespace(id=alice.id, bot=False, guild=guild, activities=[])
        alice.activities = [SimpleNamespace(type=discord.ActivityType.playing, name=gname)]
        await cog.on_presence_update(b, alice)
        t["now"] += datetime.timedelta(seconds=secs)
        b2 = SimpleNamespace(id=alice.id, bot=False, guild=guild, activities=list(alice.activities))
        alice.activities = []
        await cog.on_presence_update(b2, alice)

    stats = await db.elites.get_user_weekly_elite_stats(alice.id, guild.id, datetime.date(2026, 6, 1), datetime.date(2026, 6, 7))
    assert stats["gamer_variety"] == 2
