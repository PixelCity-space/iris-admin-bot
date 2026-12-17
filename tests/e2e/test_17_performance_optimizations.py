"""Targeted tests verifying performance optimizations preserve exact behavior."""

import asyncio
import datetime
import logging
from types import SimpleNamespace

import discord
from PIL import Image, ImageDraw

from iris.config import Config
from iris.db import telemetry as db_telemetry
from iris.discord.cogs.analytics import AnalyticsCog
from iris.discord.cogs.archive import ArchiveCog
from iris.discord.cogs.elites import ElitesCog
from iris.discord.cogs.events import EventsCog
from iris.discord.cogs.export import ExportCog
from iris.discord.cogs.logging import LoggingCog
from iris.rendering import charts
from iris.rendering.cards import (
    _OUTER_CARD_CACHE,
    _PREPARED_BG_CACHE,
    _fit_text,
    _load_font,
)
from iris.rendering.charts import draw_user_activity_chart
from iris.services.activity import ActivityTracker
from iris.services.card_assets import _normalize_avatar_url, get_welcome_card
from iris.services.exporter import build_server_section
from iris.services.voice_rules import VoiceSession
from iris.services.voice_tracker import VoiceTracker
from tests.e2e.fakes import FakeInteraction, FakeMessage, move_member_voice


async def test_archive_cog_live_batch_buffering_and_flush(e2e_env):
    bot, guild, db, refs = e2e_env
    alice = guild.add_member(111, "alice")
    cog = ArchiveCog(bot)

    await cog.cog_load()
    try:
        for i in range(1, 5):
            msg = FakeMessage(20000 + i, refs["general"], alice, content=f"buffered {i}")
            await cog.on_message(msg)

        assert len(bot.archive.pending_messages) == 4
        assert await db.archive.get_message(20001) is None

        await cog.flush_pending_messages()
        assert len(bot.archive.pending_messages) == 0
        for i in range(1, 5):
            row = await db.archive.get_message(20000 + i)
            assert row is not None and row["content"] == f"buffered {i}"
    finally:
        await cog.cog_unload()


async def test_uncached_edit_respects_bot_filter_without_updating_archive(e2e_env):
    bot, guild, db, refs = e2e_env
    other_bot = guild.add_member(888, "other_bot", bot=True)
    await db.archive.insert_message(
        21001, guild.id, refs["general"].id, other_bot.id, other_bot.name, True, "original", "",
        datetime.datetime.now(datetime.UTC),
    )

    archive_cog = ArchiveCog(bot)
    bot.cogs["ArchiveCog"] = archive_cog
    log_cog = LoggingCog(bot)
    edit_payload = SimpleNamespace(
        guild_id=guild.id,
        channel_id=refs["general"].id,
        message_id=21001,
        cached_message=None,
        data={"content": "edited", "author": {}},
    )
    await archive_cog.on_raw_message_edit(edit_payload)
    await log_cog.on_raw_message_edit(edit_payload)
    stored = await db.archive.get_message(21001)
    assert stored["content"] == "original"
    assert len(refs["logs"].messages) == 0


async def test_chart_cache_returns_fresh_independent_buffers():
    today = datetime.date(2026, 12, 13)
    rows = [(today - datetime.timedelta(days=1), 10.0, 5.0), (today, 25.0, 12.0)]

    buf1 = draw_user_activity_chart(rows, "Test Chart")
    buf2 = draw_user_activity_chart(rows, "Test Chart")
    assert buf1 is not None and buf2 is not None
    assert buf1 is not buf2
    data1 = buf1.read()
    buf1.close()
    data2 = buf2.read()
    assert data1 == data2 and len(data1) > 100


async def test_welcome_card_caches_prepared_background_without_raw_bytes_key():
    _PREPARED_BG_CACHE.clear()
    buf = await get_welcome_card(
        avatar_url=None,
        main_text="Welcome Alice",
        sub_text="Member #1",
        bg_urls=["assets/images/boost_bg.png"],
        style_config={"card_width": 800, "card_height": 300},
    )
    assert len(buf.getvalue()) > 100
    assert any(k[0] == "assets/images/boost_bg.png" for k in _PREPARED_BG_CACHE)


async def test_exporter_server_section_counts_role_members_accurately(e2e_env):
    bot, guild, db, refs = e2e_env
    r_vip = guild.add_role(3050, "VIP", position=3)
    alice = guild.add_member(111, "alice", roles=[guild.default_role, r_vip])
    bob = guild.add_member(222, "bob", roles=[guild.default_role, r_vip])
    _ = (alice, bob)

    server_data, _ = build_server_section(guild)
    vip_entry = next(r for r in server_data["roles"] if r["id"] == r_vip.id)
    assert vip_entry["member_count"] == 2


async def test_activity_tracker_reaction_cooldown_dict_is_bounded(e2e_env, monkeypatch):
    bot, guild, db, refs = e2e_env
    tracker = ActivityTracker(bot)
    monkeypatch.setattr(Config, "REACTION_COOLDOWN_SECONDS", 15)
    now = datetime.datetime.now(datetime.UTC)
    for uid in range(1, 5010):
        tracker.should_award_reaction(guild.id, uid, 90000 + uid, now)
    assert len(tracker._reaction_last_awarded) == 5000


async def test_voice_channel_sync_transitions_multiple_members_cleanly(e2e_env):
    bot, guild, db, refs = e2e_env
    alice = guild.add_member(111, "alice")
    bob = guild.add_member(222, "bob")
    tracker = VoiceTracker(bot)

    b1, a1 = move_member_voice(alice, refs["voice1"])
    await tracker.handle_voice_state_update(alice, b1, a1)
    assert tracker.active_sessions[(guild.id, alice.id)].multiplier == 0

    b2, a2 = move_member_voice(bob, refs["voice1"])
    await tracker.handle_voice_state_update(bob, b2, a2)
    assert tracker.active_sessions[(guild.id, alice.id)].multiplier == Config.POINTS_VOICE
    assert tracker.active_sessions[(guild.id, bob.id)].multiplier == Config.POINTS_VOICE

    # Bob leaves -> Alice transitions back to Solo (0) cleanly.
    b3, a3 = move_member_voice(bob, None)
    await tracker.handle_voice_state_update(bob, b3, a3)
    assert (guild.id, bob.id) not in tracker.active_sessions
    assert tracker.active_sessions[(guild.id, alice.id)].multiplier == 0
    assert isinstance(discord.Permissions.none(), discord.Permissions)


async def test_db_telemetry_logs_slow_queries_and_acquire_as_warning(e2e_env, monkeypatch, caplog):
    bot, guild, db, refs = e2e_env
    alice = guild.add_member(111, "alice")

    # Normal fast query stays silent under default 200ms threshold.
    with caplog.at_level(logging.WARNING, logger="ActivityBot"):
        await db.activity.record_message_activity(alice.id, guild.id, refs["general"].id, points=5.0)
    assert not any("[SLOW QUERY]" in r.message for r in caplog.records)

    # Simulate slow query execution & slow pool acquire with deterministic clock ticks.
    ticks = iter([10.0, 10.25, 20.0, 20.35])
    monkeypatch.setattr(db_telemetry.time, "perf_counter", lambda: next(ticks))
    monkeypatch.setitem(
        Config.LOGGING,
        "db_telemetry",
        {"enabled": True, "slow_query_ms": 200, "slow_acquire_ms": 100},
    )

    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="ActivityBot"):
        await db.history.log_roles_batch([(alice.id, guild.id, "Stellaris", "ADDED")])

    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert any("[SLOW DB ACQUIRE]" in r.message and "250.0ms" in r.message for r in warnings)
    slow_q = [r.message for r in warnings if "[SLOW QUERY]" in r.message]
    assert len(slow_q) == 1
    assert "350.0ms" in slow_q[0]
    assert "executemany, batch=1" in slow_q[0]
    assert "Stellaris" not in slow_q[0]

    # Disabled telemetry suppresses slow warnings.
    ticks_disabled = iter([1.0, 5.0, 1.0, 5.0])
    monkeypatch.setattr(db_telemetry.time, "perf_counter", lambda: next(ticks_disabled))
    monkeypatch.setitem(Config.LOGGING, "db_telemetry", {"enabled": False, "slow_query_ms": 1, "slow_acquire_ms": 1})
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="ActivityBot"):
        await db.activity.get_user_data(alice.id, guild.id)
    assert len(caplog.records) == 0


async def test_server_analysis_ttl_cache_skips_repeat_db_queries(e2e_env, monkeypatch):
    bot, guild, db, refs = e2e_env
    alice = guild.add_member(111, "alice")
    now = datetime.datetime.now(datetime.UTC)
    await db.voice.start_voice_session(alice.id, guild.id, refs["voice1"].id, now - datetime.timedelta(minutes=15), 2.0, False, None)
    await db.voice.finalize_voice_session_tx(alice.id, guild.id, refs["voice1"].id, now, 2.0, False, None, True)

    calls = {"count": 0}
    orig = db.analytics.get_voice_usage_raw

    async def spy_voice(*args, **kwargs):
        calls["count"] += 1
        return await orig(*args, **kwargs)

    monkeypatch.setattr(db.analytics, "get_voice_usage_raw", spy_voice)
    cog = AnalyticsCog(bot)

    inter1 = FakeInteraction(guild, alice)
    await cog.server_analysis.callback(cog, inter1, type="voice", timeframe="30")
    inter2 = FakeInteraction(guild, alice)
    await cog.server_analysis.callback(cog, inter2, type="voice", timeframe="30")

    assert calls["count"] == 1
    assert inter1.replies[0]["file"] is not None
    assert inter2.replies[0]["file"] is not None


async def test_reaction_author_lookup_deduplicates_inflight_fetches(e2e_env, monkeypatch):
    bot, guild, db, refs = e2e_env
    alice = guild.add_member(111, "alice")
    target_msg = FakeMessage(55501, refs["general"], alice, content="popular post")
    refs["general"].messages.append(target_msg)

    fetch_calls = {"count": 0}
    orig_fetch = refs["general"].fetch_message

    async def slow_fetch(mid: int):
        fetch_calls["count"] += 1
        await asyncio.sleep(0.02)
        return await orig_fetch(mid)

    monkeypatch.setattr(refs["general"], "fetch_message", slow_fetch)
    tracker = ActivityTracker(bot)

    results = await asyncio.gather(
        *(tracker.resolve_message_author_info(refs["general"], 55501) for _ in range(10))
    )
    assert fetch_calls["count"] == 1
    assert all(res == (alice.id, False) for res in results)


async def test_fit_text_binary_search_truncates_within_max_width():
    canvas = Image.new("RGBA", (400, 100), (0, 0, 0, 0))
    draw = ImageDraw.Draw(canvas)
    text, font, tw, _ = _fit_text(draw, "A_Very_Long_Username_That_Must_Be_Truncated_Cleanly", None, 20, 14, 90)
    assert text.endswith("...")
    assert tw <= 90
    assert _load_font(None, 14) is not None


async def test_activity_tracker_coalesces_messages_and_reactions_when_buffering(e2e_env):
    bot, guild, db, refs = e2e_env
    alice = guild.add_member(111, "alice")
    bob = guild.add_member(222, "bob")
    cog = EventsCog(bot)
    await cog.cog_load()
    try:
        for i in range(1, 4):
            await cog.on_message(FakeMessage(60000 + i, refs["general"], alice, content=f"msg {i}"))
        await cog.on_raw_reaction_add(
            SimpleNamespace(
                guild_id=guild.id,
                channel_id=refs["general"].id,
                user_id=bob.id,
                member=bob,
                message_id=60001,
                emoji="🔥",
            )
        )
        # Buffered in memory before flush.
        assert await db.activity.get_user_data(alice.id, guild.id) is None

        await bot.activity_tracker.buffer.flush()
        alice_row = await db.activity.get_user_data(alice.id, guild.id)
        bob_row = await db.activity.get_user_data(bob.id, guild.id)
        assert alice_row is not None and alice_row["message_count"] == 3
        assert bob_row is not None and bob_row["reaction_count"] == 1
    finally:
        await cog.cog_unload()


async def test_stats_engine_leaderboard_cache_invalidates_on_activity_mutation(e2e_env, monkeypatch):
    bot, guild, db, refs = e2e_env
    alice = guild.add_member(111, "alice")
    await db.activity.record_message_activity(alice.id, guild.id, refs["general"].id, points=10.0)

    calls = {"lb": 0}
    orig_lb = db.stats.get_leaderboard_data

    async def spy_lb(*args, **kwargs):
        lb_calls_count = calls["lb"] = calls["lb"] + 1
        _ = lb_calls_count
        return await orig_lb(*args, **kwargs)

    monkeypatch.setattr(db.stats, "get_leaderboard_data", spy_lb)

    top1, _ = await bot.engine.get_leaderboard(guild, timeframe="alltime")
    top2, _ = await bot.engine.get_leaderboard(guild, timeframe="alltime")
    assert calls["lb"] == 1
    assert top1[0].points == top2[0].points == 10.0

    # Activity write bumps epoch -> next read refreshes from DB.
    await db.activity.record_message_activity(alice.id, guild.id, refs["general"].id, points=15.0)
    top3, _ = await bot.engine.get_leaderboard(guild, timeframe="alltime")
    assert calls["lb"] == 2
    assert top3[0].points == 25.0


async def test_stats_engine_profile_bundle_reuses_rank_cache(e2e_env, monkeypatch):
    bot, guild, db, refs = e2e_env
    alice = guild.add_member(111, "alice")
    await db.activity.record_message_activity(alice.id, guild.id, refs["general"].id, points=20.0)

    include_flags: list[bool] = []
    orig_bundle = db.stats.get_user_profile_bundle

    async def spy_bundle(*args, **kwargs):
        include_flags.append(kwargs.get("include_rank", True))
        return await orig_bundle(*args, **kwargs)

    monkeypatch.setattr(db.stats, "get_user_profile_bundle", spy_bundle)

    b1 = await bot.engine.get_full_profile_bundle(guild, alice)
    b2 = await bot.engine.get_full_profile_bundle(guild, alice)
    assert include_flags == [True, False]
    assert b1["profile"].rank == 1 and b2["profile"].rank == 1


async def test_archive_prune_chunks_deletes_and_card_helpers(e2e_env, monkeypatch):
    _bot, guild, db, refs = e2e_env
    alice = guild.add_member(111, "alice")
    old_ts = datetime.datetime.now(datetime.UTC) - datetime.timedelta(days=60)
    fresh_ts = datetime.datetime.now(datetime.UTC)
    await db.archive.insert_messages_batch([
        (71001, guild.id, refs["general"].id, alice.id, alice.name, False, "old1", "", old_ts),
        (71002, guild.id, refs["general"].id, alice.id, alice.name, False, "old2", "", old_ts),
        (71003, guild.id, refs["general"].id, alice.id, alice.name, False, "old3", "", old_ts),
        (71004, guild.id, refs["general"].id, alice.id, alice.name, False, "fresh", "", fresh_ts),
    ])

    monkeypatch.setattr("iris.db.repositories.archive._PRUNE_BATCH_SIZE", 2)
    deleted = await db.archive.prune_database(retention_days=30)
    assert deleted == 3
    assert await db.archive.get_message(71004) is not None

    assert _normalize_avatar_url("https://cdn.discordapp.com/avatars/1/abc.png") == (
        "https://cdn.discordapp.com/avatars/1/abc.png?size=256"
    )
    assert _normalize_avatar_url("https://cdn.discordapp.com/avatars/1/abc.png?size=512") == (
        "https://cdn.discordapp.com/avatars/1/abc.png?size=512"
    )
    assert len(_OUTER_CARD_CACHE) >= 1


async def test_reaction_interaction_logs_batch_and_leaderboard_folds_pending_in_ram(e2e_env, monkeypatch):
    bot, guild, db, refs = e2e_env
    alice = guild.add_member(111, "alice")
    bob = guild.add_member(222, "bob")
    target_msg = FakeMessage(61001, refs["general"], alice, content="nice post")
    refs["general"].messages.append(target_msg)
    bot.activity_tracker.cache_message_author(target_msg.id, alice.id, False)

    await db.activity.record_message_activity(alice.id, guild.id, refs["general"].id, points=10.0)
    lb_calls = {"count": 0}
    orig_lb = db.stats.get_leaderboard_data

    async def spy_lb(*args, **kwargs):
        lb_calls["count"] += 1
        return await orig_lb(*args, **kwargs)

    monkeypatch.setattr(db.stats, "get_leaderboard_data", spy_lb)

    cog = EventsCog(bot)
    await cog.cog_load()
    try:
        # Warm leaderboard cache first.
        top1, _ = await bot.engine.get_leaderboard(guild, timeframe="alltime")
        assert lb_calls["count"] == 1
        assert top1[0].points == 10.0

        # React while buffering enabled -> no immediate single-row DB insert, buffered instead.
        single_log_calls = {"count": 0}
        orig_log_rx = db.activity.log_reaction_interaction

        async def spy_log_rx(*args, **kwargs):
            single_log_calls["count"] += 1
            return await orig_log_rx(*args, **kwargs)

        monkeypatch.setattr(db.activity, "log_reaction_interaction", spy_log_rx)

        await cog.on_raw_reaction_add(
            SimpleNamespace(
                guild_id=guild.id,
                channel_id=refs["general"].id,
                user_id=bob.id,
                member=bob,
                message_id=target_msg.id,
                emoji="🔥",
            )
        )
        assert single_log_calls["count"] == 0
        assert len(bot.activity_tracker.buffer.reaction_logs) == 1

        # Calling get_leaderboard with active buffered events + new live voice peer reuses DB cache
        # while still reflecting Bob's pending reaction points in RAM!
        live = {
            (guild.id, bob.id): VoiceSession(
                started_at=datetime.datetime.now(datetime.UTC),
                multiplier=2.0,
                is_streaming=False,
                stream_name=None,
                is_qualified=False,
            )
        }
        top2, _ = await bot.engine.get_leaderboard(guild, timeframe="alltime", live_voice_sessions=live)
        assert lb_calls["count"] == 1
        bob_entry = next(e for e in top2 if e.user_id == bob.id)
        assert bob_entry.points >= Config.POINTS_REACTION

        # Flush persists buffered reaction_history row in the shared batch.
        await bot.activity_tracker.buffer.flush()
        async with db.pool.acquire() as conn:
            rx_count = await conn.fetchval("SELECT COUNT(*) FROM reaction_history WHERE guild_id = $1", guild.id)
        assert rx_count == 1
    finally:
        await cog.cog_unload()


async def test_voice_finalize_skips_extra_get_user_data_and_elites_cache_invalidates(e2e_env, monkeypatch):
    bot, guild, db, refs = e2e_env
    alice = guild.add_member(111, "alice")
    bob = guild.add_member(222, "bob")

    t0 = datetime.datetime(2026, 12, 13, 18, 0, tzinfo=datetime.UTC)
    now_ref = {"t": t0}
    monkeypatch.setattr("iris.services.voice_tracker.utc_now", lambda: now_ref["t"])

    get_user_calls = {"count": 0}
    orig_get_user = db.activity.get_user_data

    async def spy_get_user(*args, **kwargs):
        get_user_calls["count"] += 1
        return await orig_get_user(*args, **kwargs)

    monkeypatch.setattr(db.activity, "get_user_data", spy_get_user)

    move_member_voice(bob, refs["voice1"])
    b, a = move_member_voice(alice, refs["voice1"])
    await bot.voice_tracker.handle_voice_state_update(alice, b, a)

    now_ref["t"] = t0 + datetime.timedelta(minutes=20)
    b, a = move_member_voice(alice, None)
    await bot.voice_tracker.handle_voice_state_update(alice, b, a)

    assert refs["r_basic"] in alice.roles
    assert get_user_calls["count"] == 0

    # Elites weekly stats cache hits when epoch unchanged and invalidates after game minutes mutation.
    cog = ElitesCog(bot)
    elite_calls = {"count": 0}
    orig_weekly = db.elites.get_weekly_elite_stats

    async def spy_weekly(*args, **kwargs):
        elite_calls["count"] += 1
        return await orig_weekly(*args, **kwargs)

    monkeypatch.setattr(db.elites, "get_weekly_elite_stats", spy_weekly)

    await cog.service.get_weekly_standings_data(guild, alice.id, now=t0)
    await cog.service.get_weekly_standings_data(guild, bob.id, now=t0)
    assert elite_calls["count"] == 1

    # Repeat call for Alice within same epoch reuses cached user weekly stats + wins too.
    user_calls = {"count": 0}
    orig_user_weekly = db.elites.get_user_weekly_elite_stats

    async def spy_user_weekly(*args, **kwargs):
        user_calls["count"] += 1
        return await orig_user_weekly(*args, **kwargs)

    monkeypatch.setattr(db.elites, "get_user_weekly_elite_stats", spy_user_weekly)
    await cog.service.get_weekly_standings_data(guild, alice.id, now=t0)
    assert user_calls["count"] == 0

    await db.games.add_game_minutes(alice.id, guild.id, "WoW", 30.0)
    await cog.service.get_weekly_standings_data(guild, alice.id, now=t0)
    assert elite_calls["count"] == 2
    assert user_calls["count"] == 1


async def test_games_end_batch_me_selective_flush_and_inactivity_skips_departed(e2e_env, monkeypatch):
    bot, guild, db, refs = e2e_env
    alice = guild.add_member(111, "alice")
    bob = guild.add_member(222, "bob")

    # 1. Batch end_game_sessions_batch deletes multiple keys in one UNNEST query.
    t0 = datetime.datetime(2026, 12, 13, 12, 0, tzinfo=datetime.UTC)
    await db.games.start_game_sessions_batch([
        (alice.id, guild.id, "WoW", t0),
        (bob.id, guild.id, "Dota2", t0),
    ])
    ended = await db.games.end_game_sessions_batch([
        (alice.id, guild.id, "WoW"),
        (bob.id, guild.id, "Dota2"),
        (999999, guild.id, "NonExistent"),
    ])
    assert set(ended.keys()) == {(alice.id, guild.id, "WoW"), (bob.id, guild.id, "Dota2")}
    assert await db.games.get_active_game_sessions() == {}

    # 2. /me (get_full_profile_bundle) skips buffer flush when caller has no buffered events.
    await db.activity.record_message_activity(alice.id, guild.id, refs["general"].id, points=10.0)
    bot.activity_tracker.buffer.enabled = True
    bot.activity_tracker.buffer.enqueue_activity(
        user_id=bob.id,
        guild_id=guild.id,
        channel_id=refs["general"].id,
        now=t0,
        joined_at=None,
        msg_inc=1,
        points_inc=2.0,
    )
    flush_calls = {"count": 0}
    orig_flush = bot.activity_tracker.buffer.flush

    async def spy_flush():
        flush_calls["count"] += 1
        return await orig_flush()

    monkeypatch.setattr(bot.activity_tracker.buffer, "flush", spy_flush)
    await bot.engine.get_full_profile_bundle(guild, alice)
    assert flush_calls["count"] == 0
    await bot.engine.get_full_profile_bundle(guild, bob)
    assert flush_calls["count"] == 1

    # 3. Inactivity sweep queries only users currently present in the guild.
    old_dt = (t0 - datetime.timedelta(days=30)).replace(tzinfo=None)
    await db.activity.update_activity(888888, guild.id)
    async with db.pool.acquire() as conn:
        await conn.execute("UPDATE user_activity SET last_active = $1 WHERE user_id = $2", old_dt, 888888)
    inactive = await db.activity.get_inactive_users(
        guild.id, Config.STAGE_1_DAYS, user_ids=[alice.id, bob.id]
    )
    assert 888888 not in inactive


async def test_domain_epochs_chart_quantization_voice_skip_and_archive_in_buffer_edit(e2e_env, monkeypatch):
    bot, guild, db, refs = e2e_env
    alice = guild.add_member(111, "alice")
    bob = guild.add_member(222, "bob")
    charlie = guild.add_member(333, "charlie")

    # 1. Plain message activity does NOT bust AnalyticsService voice chart or ElitesService caches.
    now = datetime.datetime.now(datetime.UTC)
    await db.voice.start_voice_session(alice.id, guild.id, refs["voice1"].id, now - datetime.timedelta(minutes=10), 2.0, False, None)
    await db.voice.finalize_voice_session_tx(alice.id, guild.id, refs["voice1"].id, now, 2.0, False, None, True)
    await db.games.add_game_minutes(alice.id, guild.id, "WoW", 30.0)

    voice_calls = {"count": 0}
    orig_voice = db.analytics.get_voice_usage_raw

    async def spy_voice(*args, **kwargs):
        voice_calls["count"] += 1
        return await orig_voice(*args, **kwargs)

    elite_calls = {"count": 0}
    orig_elite = db.elites.get_weekly_elite_stats

    async def spy_elite(*args, **kwargs):
        elite_calls["count"] += 1
        return await orig_elite(*args, **kwargs)

    monkeypatch.setattr(db.analytics, "get_voice_usage_raw", spy_voice)
    monkeypatch.setattr(db.elites, "get_weekly_elite_stats", spy_elite)

    analytics_cog = AnalyticsCog(bot)
    elites_cog = ElitesCog(bot)
    await analytics_cog.service.get_analysis_chart(guild, "voice", "30")
    await elites_cog.service.get_weekly_standings_data(guild, alice.id, now=now)

    await db.activity.record_message_activity(alice.id, guild.id, refs["general"].id, points=5.0, has_media=False)
    await analytics_cog.service.get_analysis_chart(guild, "voice", "30")
    await elites_cog.service.get_weekly_standings_data(guild, alice.id, now=now)
    assert voice_calls["count"] == 1
    assert elite_calls["count"] == 1

    # 2. Sub-integer live voice fluctuations reuse quantized chart cache.
    today = datetime.date(2026, 12, 13)
    c1 = draw_user_activity_chart([(today, 10.1, 5.1)], "Quantized")
    c2 = draw_user_activity_chart([(today, 10.4, 5.4)], "Quantized")
    assert c1 is not None and c2 is not None and c1.getvalue() == c2.getvalue()

    # 3. VoiceTracker skips _sync_channel_members peer scans on mute toggle and >=3-human join.
    for m in (alice, bob):
        b, a = move_member_voice(m, refs["voice1"])
        await bot.voice_tracker.handle_voice_state_update(m, b, a)

    sync_calls = {"count": 0}
    orig_sync = bot.voice_tracker._sync_channel_members

    async def spy_sync(*args, **kwargs):
        sync_calls["count"] += 1
        return await orig_sync(*args, **kwargs)

    monkeypatch.setattr(bot.voice_tracker, "_sync_channel_members", spy_sync)
    b_mute, a_mute = move_member_voice(alice, refs["voice1"], self_mute=True)
    await bot.voice_tracker.handle_voice_state_update(alice, b_mute, a_mute)
    assert sync_calls["count"] == 0

    b3, a3 = move_member_voice(charlie, refs["voice1"])
    await bot.voice_tracker.handle_voice_state_update(charlie, b3, a3)
    # Called once for after.channel, and returned early without evaluating peers.
    assert sync_calls["count"] == 1

    # 4. ArchiveCog updates buffered messages in memory without triggering DB flush.
    archive_cog = ArchiveCog(bot)
    await archive_cog.cog_load()
    try:
        flush_calls = {"count": 0}
        orig_arch_flush = archive_cog.flush_pending_messages

        async def spy_arch_flush():
            flush_calls["count"] += 1
            return await orig_arch_flush()

        monkeypatch.setattr(archive_cog, "flush_pending_messages", spy_arch_flush)
        await archive_cog.on_message(FakeMessage(88001, refs["general"], alice, content="before edit"))
        await archive_cog.on_raw_message_edit(
            SimpleNamespace(
                guild_id=guild.id,
                channel_id=refs["general"].id,
                message_id=88001,
                cached_message=None,
                data={"content": "after edit", "author": {"id": str(alice.id), "bot": False}},
            )
        )
        assert flush_calls["count"] == 0
        pending = await bot.archive.resolve_pending_message(88001)
        assert pending is not None and pending["content"] == "after edit"
    finally:
        bot.archive.pending_messages.clear()
        await archive_cog.cog_unload()


async def test_analytics_no_double_cache_elites_media_only_flush_game_cache_and_export_bounds(e2e_env, monkeypatch):
    bot, guild, db, refs = e2e_env
    alice = guild.add_member(111, "alice")
    bob = guild.add_member(222, "bob")
    now = datetime.datetime.now(datetime.UTC)

    # 1. AnalyticsService does not duplicate rendered PNGs into charts._CHART_CACHE.
    await db.voice.start_voice_session(alice.id, guild.id, refs["voice1"].id, now - datetime.timedelta(minutes=10), 2.0, False, None)
    await db.voice.finalize_voice_session_tx(alice.id, guild.id, refs["voice1"].id, now, 2.0, False, None, True)
    charts._CHART_CACHE.clear()
    analytics_cog = AnalyticsCog(bot)
    res = await analytics_cog.service.get_analysis_chart(guild, "voice", "30")
    assert res is not None
    assert len(charts._CHART_CACHE) == 0

    # 2. ElitesCog skips ActivityBuffer flush when only non-media events are buffered.
    bot.activity_tracker.buffer.enabled = True
    bot.activity_tracker.buffer.enqueue_activity(
        user_id=alice.id,
        guild_id=guild.id,
        channel_id=refs["general"].id,
        now=now,
        joined_at=None,
        msg_inc=2,
        points_inc=5.0,
    )
    flush_calls = {"count": 0}
    orig_flush = bot.activity_tracker.buffer.flush

    async def spy_flush():
        flush_calls["count"] += 1
        return await orig_flush()

    monkeypatch.setattr(bot.activity_tracker.buffer, "flush", spy_flush)
    elites_cog = ElitesCog(bot)
    await elites_cog._build_weekly_view(guild, alice.id)
    assert flush_calls["count"] == 0
    bot.activity_tracker.buffer.user_updates.clear()
    bot.activity_tracker.buffer.daily_updates.clear()

    # 3. GameTracker caches normalized game names and clears cache on config changes.
    monkeypatch.setattr(Config, "DEFAULT_GAMES", {"League of Legends": "LoL"})
    monkeypatch.setattr(Config, "GAME_ROLE_PREFIX", "G:")
    playing = discord.Activity(type=discord.ActivityType.playing, name="League of Legends")
    alice.activities = [playing]
    assert bot.tracker._extract_activities(alice) == ({"G:LoL"}, False)
    assert bot.tracker._resolved_game_cache["League of Legends"] == "G:LoL"
    monkeypatch.setattr(Config, "GAME_ROLE_PREFIX", "Play:")
    assert bot.tracker._extract_activities(alice) == ({"Play:LoL"}, False)

    # 4. GameTracker startup sync batches stale Spotify closures via add_spotify_minutes_batch.
    old_start = now - datetime.timedelta(minutes=20)
    await db.games.start_game_sessions_batch([
        (alice.id, guild.id, "Spotify", old_start),
        (bob.id, guild.id, "Spotify", old_start),
    ])
    alice.activities = []
    bob.activities = []
    bot.tracker.active_sessions[(alice.id, guild.id, "Spotify")] = old_start
    bot.tracker.active_sessions[(bob.id, guild.id, "Spotify")] = old_start

    batch_calls = {"count": 0}
    orig_spot_batch = db.activity.add_spotify_minutes_batch

    async def spy_spot_batch(records):
        batch_calls["count"] += 1
        return await orig_spot_batch(records)

    monkeypatch.setattr(db.activity, "add_spotify_minutes_batch", spy_spot_batch)
    await bot.tracker.sync_guild_games_on_ready(guild, [alice, bob])
    assert batch_calls["count"] == 1
    alice_row = await db.activity.get_user_data(alice.id, guild.id)
    bob_row = await db.activity.get_user_data(bob.id, guild.id)
    assert alice_row is not None and alice_row["spotify_minutes"] >= 19.0
    assert bob_row is not None and bob_row["spotify_minutes"] >= 19.0

    # 5. Export queries bound stream_history by REPORT_LOG_LIMIT and game players by 25 per game.
    monkeypatch.setattr(Config, "REPORT_LOG_LIMIT", 2)
    async with db.pool.acquire() as conn:
        for idx in range(4):
            ts = (now - datetime.timedelta(minutes=idx + 1)).replace(tzinfo=None)
            await conn.execute(
                "INSERT INTO voice_sessions (user_id, guild_id, channel_id, start_time, end_time, duration_minutes, stream_detail, is_streaming) "
                "VALUES ($1, $2, $3, $4, $4, 5.0, $5, TRUE)",
                alice.id, guild.id, refs["voice1"].id, ts, f"Stream {idx}",
            )
    export_cog = ExportCog(bot)
    payload = await export_cog.exporter.build_export(guild, section="logs", days=30)
    assert len(payload["logs"]["streams"]) == 2
    assert payload["meta"]["summary"]["streams"] == 2

    await db.games.add_game_minutes_batch([(1000 + i, guild.id, "G:Chess", float(i + 1)) for i in range(30)])
    limited_players = await db.games.get_all_game_players(guild.id, limit_per_game=25)
    assert len(limited_players) == 25
    assert float(limited_players[0]["total_minutes"]) == 30.0



