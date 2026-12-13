"""Targeted tests verifying performance optimizations preserve exact behavior."""

import asyncio
import datetime
import logging
from types import SimpleNamespace

import discord
from PIL import Image, ImageDraw

from iris.config import Config
from iris.db import telemetry as db_telemetry
from iris.discord.cogs.archive import ArchiveCog
from iris.discord.cogs.events import EventsCog
from iris.discord.cogs.logging import LoggingCog
from iris.discord.cogs.reports import ReportsCog
from iris.rendering.cards import _PREPARED_BG_CACHE, _fit_text, _load_font, get_welcome_card
from iris.rendering.charts import draw_user_activity_chart
from iris.services.exporter import build_server_section
from iris.services.voice_tracker import VoiceTracker
from tests.e2e.harness import FakeInteraction, FakeMessage, move_member_voice


async def test_archive_cog_live_batch_buffering_and_flush(e2e_env):
    bot, guild, db, refs = e2e_env
    alice = guild.add_member(111, "alice")
    cog = ArchiveCog(bot)

    cog.cog_load()
    try:
        for i in range(1, 5):
            msg = FakeMessage(20000 + i, refs["general"], alice, content=f"buffered {i}")
            await cog.on_message(msg)

        assert len(cog._pending_messages) == 4
        assert await db.archive.get_message(20001) is None

        await cog.flush_pending_messages()
        assert len(cog._pending_messages) == 0
        for i in range(1, 5):
            row = await db.archive.get_message(20000 + i)
            assert row is not None and row["content"] == f"buffered {i}"
    finally:
        cog.cog_unload()


async def test_uncached_edit_respects_bot_filter_without_updating_archive(e2e_env):
    bot, guild, db, refs = e2e_env
    other_bot = guild.add_member(888, "other_bot", bot=True)
    await db.archive.insert_message(
        21001, guild.id, refs["general"].id, other_bot.id, other_bot.name, True, "original", "",
        datetime.datetime.now(datetime.timezone.utc),
    )

    log_cog = LoggingCog(bot)
    await log_cog.on_raw_message_edit(
        SimpleNamespace(
            guild_id=guild.id,
            channel_id=refs["general"].id,
            message_id=21001,
            cached_message=None,
            data={"content": "edited", "author": {}},
        )
    )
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
    assert any(k[0] == "assets/images/boost_bg.png" for k in _PREPARED_BG_CACHE.keys())


async def test_exporter_server_section_counts_role_members_accurately(e2e_env):
    bot, guild, db, refs = e2e_env
    r_vip = guild.add_role(3050, "VIP", position=3)
    alice = guild.add_member(111, "alice", roles=[guild.default_role, r_vip])
    bob = guild.add_member(222, "bob", roles=[guild.default_role, r_vip])
    _ = (alice, bob)

    server_data, _ = build_server_section(guild)
    vip_entry = next(r for r in server_data["roles"] if r["id"] == r_vip.id)
    assert vip_entry["member_count"] == 2


async def test_events_cog_reaction_cooldown_dict_is_bounded(e2e_env, monkeypatch):
    bot, guild, db, refs = e2e_env
    cog = EventsCog(bot)
    monkeypatch.setattr(Config, "REACTION_COOLDOWN_SECONDS", 15)
    now = datetime.datetime.now(datetime.timezone.utc)
    for uid in range(1, 5010):
        cog._should_award_reaction(guild.id, uid, 90000 + uid, now)
    assert len(cog._reaction_last_awarded) == 5000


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
        await db.archive.insert_messages_batch(
            [(99001, guild.id, refs["general"].id, alice.id, alice.name, False, "secret body", "", datetime.datetime.now(datetime.timezone.utc))]
        )

    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert any("[SLOW DB ACQUIRE]" in r.message and "250.0ms" in r.message for r in warnings)
    slow_q = [r.message for r in warnings if "[SLOW QUERY]" in r.message]
    assert len(slow_q) == 1
    assert "350.0ms" in slow_q[0]
    assert "executemany, batch=1" in slow_q[0]
    assert "secret body" not in slow_q[0]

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
    now = datetime.datetime.now(datetime.timezone.utc)
    await db.voice.log_voice_session(alice.id, guild.id, refs["voice1"].id, now - datetime.timedelta(minutes=15), now, 15.0)

    calls = {"count": 0}
    orig = db.analytics.get_voice_usage_raw

    async def spy_voice(*args, **kwargs):
        calls["count"] += 1
        return await orig(*args, **kwargs)

    monkeypatch.setattr(db.analytics, "get_voice_usage_raw", spy_voice)
    cog = ReportsCog(bot)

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
    cog = EventsCog(bot)

    results = await asyncio.gather(
        *(cog._resolve_message_author_info(refs["general"], 55501) for _ in range(10))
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

