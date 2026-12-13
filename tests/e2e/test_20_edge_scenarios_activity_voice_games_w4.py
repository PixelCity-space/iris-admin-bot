"""Edge E2E Scenario Suite Part 1 (Scenarios 01-24): Activity, Voice, Alts, Inactivity & Games."""

import datetime
import logging
from types import SimpleNamespace

import discord

from iris.bot import IrisBot
from iris.config import Config
from iris.discord.cogs.archive import ArchiveCog
from iris.discord.cogs.events import EventsCog
from iris.discord.cogs.logging import LoggingCog
from tests.e2e.fakes import FakeInteraction, FakeMessage, _forbidden, move_member_voice


def _act(atype: discord.ActivityType, name: str):
    return SimpleNamespace(type=atype, name=name)


# ---------------------------------------------------------------------------
# Feature: Message Scoring, Media Detection & Shutdown Flushing (01 - 05)
# ---------------------------------------------------------------------------


async def test_edge_01_editing_message_does_not_reaward_points_or_media_bonus(e2e_env):
    bot, guild, db, refs = e2e_env
    alice = guild.add_member(111, "alice")
    events_cog = EventsCog(bot)
    log_cog = LoggingCog(bot)

    msg = FakeMessage(90101, refs["general"], alice, content="short hi")
    refs["general"].messages.append(msg)
    await events_cog.on_message(msg)

    row_before = await db.activity.get_user_data(alice.id, guild.id)
    assert row_before is not None and row_before["media_count"] == 0
    pts_before = row_before["points_total"]

    # Edit adds long text + YouTube link; only raw edit listener runs, NOT on_message.
    payload = SimpleNamespace(
        channel_id=refs["general"].id,
        message_id=msg.id,
        cached_message=msg,
        data={"content": ("word " * 80) + " https://youtu.be/abc123"},
    )
    await log_cog.on_raw_message_edit(payload)

    row_after = await db.activity.get_user_data(alice.id, guild.id)
    assert row_after["message_count"] == 1
    assert row_after["media_count"] == 0
    assert row_after["points_total"] == pts_before


async def test_edge_02_duplicate_spam_filter_catches_whitespace_and_case_across_channels(e2e_env):
    bot, guild, db, refs = e2e_env
    alice = guild.add_member(111, "alice")
    ch_memes = guild.add_channel(1099, "memes")
    cog = EventsCog(bot)

    await cog.on_message(FakeMessage(90201, refs["general"], alice, content="Hello   WORLD"))
    await cog.on_message(FakeMessage(90202, ch_memes, alice, content="hello world"))

    row = await db.activity.get_user_data(alice.id, guild.id)
    assert row is not None and row["message_count"] == 1

    async with db.pool.acquire() as conn:
        memes_count = await conn.fetchval(
            "SELECT COALESCE(SUM(messages), 0) FROM daily_stats WHERE user_id = $1 AND channel_id = $2",
            alice.id,
            ch_memes.id,
        )
    assert memes_count == 0


async def test_edge_03_plain_web_link_no_media_while_attachment_only_awards_media(e2e_env):
    bot, guild, db, refs = e2e_env
    alice = guild.add_member(111, "alice")
    cog = EventsCog(bot)

    await cog.on_message(FakeMessage(90301, refs["general"], alice, content="https://github.com/org/repo"))
    r1 = await db.activity.get_user_data(alice.id, guild.id)
    assert r1["media_count"] == 0

    await cog.on_message(
        FakeMessage(
            90302,
            refs["general"],
            alice,
            content="",
            attachments=[SimpleNamespace(url="https://cdn.example/clip.png")],
        )
    )
    r2 = await db.activity.get_user_data(alice.id, guild.id)
    assert r2["media_count"] == 1
    assert r2["points_total"] - r1["points_total"] >= Config.POINTS_MEDIA_BONUS


async def test_edge_04_reaction_to_deleted_uncached_post_caches_missing_and_avoids_repeat_fetch(e2e_env, monkeypatch):
    bot, guild, db, refs = e2e_env
    bob = guild.add_member(222, "bob")
    charlie = guild.add_member(333, "charlie")
    cog = EventsCog(bot)

    fetch_calls = {"count": 0}
    orig_fetch = refs["general"].fetch_message

    async def spy_fetch(mid: int):
        fetch_calls["count"] += 1
        return await orig_fetch(mid)

    monkeypatch.setattr(refs["general"], "fetch_message", spy_fetch)

    await cog.on_raw_reaction_add(
        SimpleNamespace(guild_id=guild.id, channel_id=refs["general"].id, user_id=bob.id, member=bob, message_id=999404, emoji="🔥")
    )
    await cog.on_raw_reaction_add(
        SimpleNamespace(guild_id=guild.id, channel_id=refs["general"].id, user_id=charlie.id, member=charlie, message_id=999404, emoji="🔥")
    )

    assert fetch_calls["count"] == 1
    bob_row = await db.activity.get_user_data(bob.id, guild.id)
    assert bob_row is not None and bob_row["reaction_count"] == 1
    async with db.pool.acquire() as conn:
        hist_count = await conn.fetchval("SELECT COUNT(*) FROM reaction_history WHERE message_id = 999404")
    assert hist_count == 0


async def test_edge_05_graceful_shutdown_flushes_activity_and_archive_before_db_close(e2e_env, monkeypatch):
    bot, guild, db, refs = e2e_env
    alice = guild.add_member(111, "alice")
    bob = guild.add_member(222, "bob")

    events_cog = EventsCog(bot)
    archive_cog = ArchiveCog(bot)
    bot.cogs["EventsCog"] = events_cog
    bot.cogs["ArchiveCog"] = archive_cog
    bot.get_cog = lambda name: bot.cogs.get(name)

    monkeypatch.setattr(Config, "LOGGING", {**Config.LOGGING, "archive": {"enabled": True, "retention_days": 30}})

    events_cog.cog_load()
    archive_cog.cog_load()
    try:
        for i in range(1, 4):
            msg = FakeMessage(90500 + i, refs["general"], alice, content=f"msg {i}")
            refs["general"].messages.append(msg)
            await events_cog.on_message(msg)
            await archive_cog.on_message(msg)
        for j in range(1, 3):
            await events_cog.on_raw_reaction_add(
                SimpleNamespace(
                    guild_id=guild.id,
                    channel_id=refs["general"].id,
                    user_id=bob.id,
                    member=bob,
                    message_id=90500 + j,
                    emoji="🔥",
                )
            )
            # Bypass per-user cooldown clock check between two test reactions so both queue into rx logs
            bot.activity_tracker._reaction_last_awarded.clear()

        order: list[str] = []
        orig_flush_act = bot.activity_tracker.flush_pending_activity
        orig_flush_arch = archive_cog.flush_pending_messages
        orig_db_close = db.close

        async def track_act():
            order.append("flush_activity")
            return await orig_flush_act()

        async def track_arch():
            order.append("flush_archive")
            return await orig_flush_arch()

        async def track_close():
            order.append("db_close")
            return await orig_db_close()

        bot.http_session = None

        async def _fake_guild_close(_self):
            return None

        # Bind IrisBot.close onto a real IrisBot instance sharing the in-memory DB & services.
        real_bot = IrisBot.__new__(IrisBot)
        real_bot.db = db
        real_bot.activity_tracker = bot.activity_tracker
        real_bot.http_session = None
        real_bot.get_cog = lambda name: bot.cogs.get(name)

        monkeypatch.setattr(bot.activity_tracker, "flush_pending_activity", track_act)
        monkeypatch.setattr(archive_cog, "flush_pending_messages", track_arch)
        monkeypatch.setattr(db, "close", track_close)
        monkeypatch.setattr(discord.ext.commands.Bot, "close", _fake_guild_close)

        await real_bot.close()

        assert order == ["flush_activity", "flush_archive", "db_close"]
    finally:
        events_cog.cog_unload()
        archive_cog.cog_unload()


# ---------------------------------------------------------------------------
# Feature: Voice Tracking, Overlaps & Multi-Channel Switching (06 - 11)
# ---------------------------------------------------------------------------


async def test_edge_06_joining_self_deafened_earns_zero_until_undeafened(e2e_env, monkeypatch):
    bot, guild, db, refs = e2e_env
    alice = guild.add_member(111, "alice")
    bob = guild.add_member(222, "bob")

    t0 = datetime.datetime(2026, 12, 13, 12, 0, tzinfo=datetime.timezone.utc)
    now_ref = {"t": t0}
    monkeypatch.setattr("iris.services.voice_tracker.utc_now", lambda: now_ref["t"])

    move_member_voice(bob, refs["voice1"])
    b, a = move_member_voice(alice, refs["voice1"], self_deaf=True)
    await bot.voice_tracker.handle_voice_state_update(alice, b, a)
    assert (guild.id, alice.id) not in bot.voice_tracker.active_sessions

    now_ref["t"] = t0 + datetime.timedelta(minutes=10)
    b, a = move_member_voice(alice, refs["voice1"], self_deaf=False)
    await bot.voice_tracker.handle_voice_state_update(alice, b, a)
    assert bot.voice_tracker.active_sessions[(guild.id, alice.id)].multiplier == Config.POINTS_VOICE

    now_ref["t"] = t0 + datetime.timedelta(minutes=30)
    b, a = move_member_voice(alice, None)
    await bot.voice_tracker.handle_voice_state_update(alice, b, a)

    row = await db.activity.get_user_data(alice.id, guild.id)
    assert row is not None
    assert abs(row["qualified_voice_minutes"] - 20.0) < 0.1
    assert abs(row["points_total"] - (20.0 * Config.POINTS_VOICE)) < 0.2
    assert refs["r_basic"] in alice.roles


async def test_edge_07_last_peer_leaving_3_person_call_drops_remaining_user_to_solo(e2e_env, monkeypatch):
    bot, guild, db, refs = e2e_env
    alice = guild.add_member(111, "alice")
    bob = guild.add_member(222, "bob")
    charlie = guild.add_member(333, "charlie")

    t0 = datetime.datetime(2026, 12, 13, 12, 0, tzinfo=datetime.timezone.utc)
    now_ref = {"t": t0}
    monkeypatch.setattr("iris.services.voice_tracker.utc_now", lambda: now_ref["t"])

    for m in (alice, bob, charlie):
        b, a = move_member_voice(m, refs["voice1"])
        await bot.voice_tracker.handle_voice_state_update(m, b, a)

    # Charlie leaves -> Alice & Bob still have peer.
    now_ref["t"] = t0 + datetime.timedelta(minutes=5)
    b, a = move_member_voice(charlie, None)
    await bot.voice_tracker.handle_voice_state_update(charlie, b, a)
    assert bot.voice_tracker.active_sessions[(guild.id, alice.id)].multiplier == Config.POINTS_VOICE

    # Bob leaves 10m later -> Alice is now Solo (0 multiplier).
    now_ref["t"] = t0 + datetime.timedelta(minutes=15)
    b, a = move_member_voice(bob, None)
    await bot.voice_tracker.handle_voice_state_update(bob, b, a)
    assert bot.voice_tracker.active_sessions[(guild.id, alice.id)].multiplier == 0
    assert bot.voice_tracker.active_sessions[(guild.id, alice.id)].is_qualified is False

    # Alice sits alone for 30m -> only initial 15m earned points.
    now_ref["t"] = t0 + datetime.timedelta(minutes=45)
    b, a = move_member_voice(alice, None)
    await bot.voice_tracker.handle_voice_state_update(alice, b, a)

    row = await db.activity.get_user_data(alice.id, guild.id)
    assert abs(row["qualified_voice_minutes"] - 15.0) < 0.1
    assert abs(row["points_total"] - (15.0 * Config.POINTS_VOICE)) < 0.2


async def test_edge_08_main_in_afk_does_not_terminate_alts_active_peer_voice_session(e2e_env, monkeypatch):
    bot, guild, db, refs = e2e_env
    main_bob = guild.add_member(100, "main_bob")
    alt_bob = guild.add_member(200, "alt_bob")
    alice = guild.add_member(111, "alice")
    monkeypatch.setattr(Config, "USER_MAPPING", {alt_bob.id: main_bob.id})

    t0 = datetime.datetime(2026, 12, 13, 13, 0, tzinfo=datetime.timezone.utc)
    now_ref = {"t": t0}
    monkeypatch.setattr("iris.services.voice_tracker.utc_now", lambda: now_ref["t"])

    move_member_voice(alice, refs["voice1"])
    b, a = move_member_voice(alt_bob, refs["voice1"])
    await bot.voice_tracker.handle_voice_state_update(alt_bob, b, a)
    assert bot.voice_tracker.active_sessions[(guild.id, main_bob.id)].multiplier == Config.POINTS_VOICE

    # Main joins AFK while Alt stays in Voice-1.
    now_ref["t"] = t0 + datetime.timedelta(minutes=10)
    b, a = move_member_voice(main_bob, refs["afk"])
    await bot.voice_tracker.handle_voice_state_update(main_bob, b, a)
    assert (guild.id, main_bob.id) in bot.voice_tracker.active_sessions
    assert bot.voice_tracker.active_sessions[(guild.id, main_bob.id)].multiplier == Config.POINTS_VOICE

    now_ref["t"] = t0 + datetime.timedelta(minutes=20)
    b, a = move_member_voice(alt_bob, None)
    await bot.voice_tracker.handle_voice_state_update(alt_bob, b, a)
    row = await db.activity.get_user_data(main_bob.id, guild.id)
    assert row is not None and abs(row["voice_minutes"] - 20.0) < 0.1


async def test_edge_09_rapid_channel_hopping_produces_non_negative_sessions_and_overlaps(e2e_env, monkeypatch):
    bot, guild, db, refs = e2e_env
    alice = guild.add_member(111, "alice")
    bob = guild.add_member(222, "bob")

    t0 = datetime.datetime(2026, 12, 13, 14, 0, tzinfo=datetime.timezone.utc)
    now_ref = {"t": t0}
    monkeypatch.setattr("iris.services.voice_tracker.utc_now", lambda: now_ref["t"])

    move_member_voice(bob, refs["voice2"])
    b, a = move_member_voice(alice, refs["voice2"])
    await bot.voice_tracker.handle_voice_state_update(alice, b, a)

    # Hop Voice-2 -> Voice-1 -> Voice-2 within 1 second.
    now_ref["t"] = t0 + datetime.timedelta(milliseconds=400)
    b, a = move_member_voice(alice, refs["voice1"])
    await bot.voice_tracker.handle_voice_state_update(alice, b, a)

    now_ref["t"] = t0 + datetime.timedelta(milliseconds=900)
    b, a = move_member_voice(alice, refs["voice2"])
    await bot.voice_tracker.handle_voice_state_update(alice, b, a)

    # Finish 10m later.
    now_ref["t"] = t0 + datetime.timedelta(minutes=10, milliseconds=900)
    b, a = move_member_voice(alice, None)
    await bot.voice_tracker.handle_voice_state_update(alice, b, a)

    async with db.pool.acquire() as conn:
        neg_sess = await conn.fetchval("SELECT COUNT(*) FROM voice_sessions WHERE duration_minutes < 0")
        neg_over = await conn.fetchval("SELECT COUNT(*) FROM voice_overlaps WHERE overlap_minutes < 0")
    assert neg_sess == 0 and neg_over == 0
    assert (guild.id, alice.id) not in bot.voice_tracker.active_sessions


async def test_edge_10_pre_downtime_and_post_boot_voice_combine_for_basic_member(e2e_env, monkeypatch):
    bot, guild, db, refs = e2e_env
    alice = guild.add_member(111, "alice")
    bob = guild.add_member(222, "bob")

    t_boot = datetime.datetime(2026, 12, 13, 15, 0, tzinfo=datetime.timezone.utc)
    now_ref = {"t": t_boot}
    monkeypatch.setattr("iris.services.voice_tracker.utc_now", lambda: now_ref["t"])
    monkeypatch.setattr("iris.discord.cogs.events.utc_now", lambda: now_ref["t"])

    # Pre-boot session had 10 minutes already elapsed before restart.
    await db.voice.start_voice_session(
        alice.id, guild.id, refs["voice1"].id, t_boot - datetime.timedelta(minutes=10), 2.0, False, "Voice", is_qualified=True
    )
    move_member_voice(alice, refs["voice1"])
    move_member_voice(bob, refs["voice1"])

    cog = EventsCog(bot)
    await cog.on_ready()

    now_ref["t"] = t_boot + datetime.timedelta(minutes=8)
    b, a = move_member_voice(alice, None)
    await bot.voice_tracker.handle_voice_state_update(alice, b, a)

    row = await db.activity.get_user_data(alice.id, guild.id)
    assert row is not None and row["qualified_voice_minutes"] >= 17.9
    assert refs["r_basic"] in alice.roles


async def test_edge_11_member_leaves_guild_mid_call_saves_stats_without_crash(e2e_env, monkeypatch):
    bot, guild, db, refs = e2e_env
    alice = guild.add_member(111, "alice")
    bob = guild.add_member(222, "bob")

    t0 = datetime.datetime(2026, 12, 13, 16, 0, tzinfo=datetime.timezone.utc)
    now_ref = {"t": t0}
    monkeypatch.setattr("iris.services.voice_tracker.utc_now", lambda: now_ref["t"])

    move_member_voice(bob, refs["voice1"])
    b, a = move_member_voice(alice, refs["voice1"])
    await bot.voice_tracker.handle_voice_state_update(alice, b, a)

    now_ref["t"] = t0 + datetime.timedelta(minutes=20)
    guild.members.remove(alice)
    b, a = move_member_voice(alice, None)
    await bot.voice_tracker.handle_voice_state_update(alice, b, a)

    row = await db.activity.get_user_data(alice.id, guild.id)
    assert row is not None and abs(row["voice_minutes"] - 20.0) < 0.1


# ---------------------------------------------------------------------------
# Feature: Linked Alt Account Edge Cases (12 - 14)
# ---------------------------------------------------------------------------


async def test_edge_12_main_and_two_alts_with_peer_record_single_overlap(e2e_env, monkeypatch):
    bot, guild, db, refs = e2e_env
    main_bob = guild.add_member(100, "main_bob")
    alt1 = guild.add_member(201, "alt1")
    alt2 = guild.add_member(202, "alt2")
    alice = guild.add_member(111, "alice")
    monkeypatch.setattr(Config, "USER_MAPPING", {alt1.id: main_bob.id, alt2.id: main_bob.id})

    t0 = datetime.datetime(2026, 12, 13, 17, 0, tzinfo=datetime.timezone.utc)
    now_ref = {"t": t0}
    monkeypatch.setattr("iris.services.voice_tracker.utc_now", lambda: now_ref["t"])

    for m in (alice, main_bob, alt1, alt2):
        b, a = move_member_voice(m, refs["voice1"])
        await bot.voice_tracker.handle_voice_state_update(m, b, a)

    now_ref["t"] = t0 + datetime.timedelta(minutes=12)
    b, a = move_member_voice(alice, None)
    await bot.voice_tracker.handle_voice_state_update(alice, b, a)

    bundle = await db.activity.get_user_profile_bundle(main_bob.id, guild.id)
    assert len(bundle["partners"]) == 1
    assert abs(bundle["partners"][0]["overlap"] - 12.0) < 0.1


async def test_edge_13_ensure_users_exist_keeps_earliest_joined_at_across_main_and_alt(e2e_env, monkeypatch):
    bot, guild, db, _refs = e2e_env
    alt_early = guild.add_member(
        200, "alt_early", joined_at=datetime.datetime(2023, 5, 1, tzinfo=datetime.timezone.utc)
    )
    main_late = guild.add_member(
        100, "main_late", joined_at=datetime.datetime(2026, 1, 1, tzinfo=datetime.timezone.utc)
    )
    # Put Main first in guild.members before Alt to test ordering invariance.
    guild.members[:] = [main_late, alt_early]
    monkeypatch.setattr(Config, "USER_MAPPING", {alt_early.id: main_late.id})

    cog = EventsCog(bot)
    await cog.on_ready()

    row = await db.activity.get_user_data(main_late.id, guild.id)
    assert row is not None
    assert row["joined_at"].year == 2023


async def test_edge_14_alt_running_me_during_live_voice_merges_main_db_stats_and_live_voice(e2e_env, monkeypatch):
    bot, guild, db, refs = e2e_env
    main_bob = guild.add_member(100, "main_bob", display_name="MainBob")
    alt_bob = guild.add_member(200, "alt_bob", display_name="AltBob")
    alice = guild.add_member(111, "alice")
    monkeypatch.setattr(Config, "USER_MAPPING", {alt_bob.id: main_bob.id})

    await db.activity.record_message_activity(main_bob.id, guild.id, refs["general"].id, points=50.0)
    t0 = datetime.datetime(2026, 12, 13, 18, 0, tzinfo=datetime.timezone.utc)
    monkeypatch.setattr("iris.services.voice_tracker.utc_now", lambda: t0)
    monkeypatch.setattr("iris.services.stats.utc_now", lambda: t0 + datetime.timedelta(minutes=10))

    move_member_voice(alice, refs["voice1"])
    b, a = move_member_voice(alt_bob, refs["voice1"])
    await bot.voice_tracker.handle_voice_state_update(alt_bob, b, a)

    from iris.discord.cogs.stats import StatsCog
    cog = StatsCog(bot)
    inter = FakeInteraction(guild, alt_bob)
    await cog.me.callback(cog, inter)

    bundle = await bot.engine.get_full_profile_bundle(
        guild, main_bob, live_voice_sessions=bot.voice_tracker.active_sessions
    )
    assert abs(bundle["profile"].points - (50.0 + 10.0 * Config.POINTS_VOICE)) < 0.2
    view = inter.replies[0]["view"]

    def _collect_texts(items):
        out = []
        for item in items:
            if hasattr(item, "content") and isinstance(item.content, str):
                out.append(item.content)
            children = getattr(item, "children", None)
            if children:
                out.extend(_collect_texts(children))
        return out

    view_texts = "\n".join(_collect_texts(view.children))
    assert "MainBob" in view_texts
    assert "70.00" in view_texts


# ---------------------------------------------------------------------------
# Feature: Inactivity Stage Transitions & Basic Member Eligibility (15 - 19)
# ---------------------------------------------------------------------------


async def test_edge_15_forbidden_on_stage1_transition_leaves_returned_at_unset_and_retries(e2e_env, monkeypatch, caplog):
    bot, guild, db, refs = e2e_env
    charlie = guild.add_member(112, "charlie", roles=[guild.default_role, refs["r_s1"]])
    orig_remove = charlie.remove_roles

    async def fail_remove(*_args, **_kwargs):
        raise _forbidden("Missing manage_roles")

    monkeypatch.setattr(charlie, "remove_roles", fail_remove)
    with caplog.at_level(logging.WARNING, logger="ActivityBot"):
        await bot.inactivity.update_stage_roles(charlie, charlie.id)

    row = await db.activity.get_user_data(charlie.id, guild.id)
    assert row is None or row.get("returned_at") is None
    assert any("Forbidden" in r.message for r in caplog.records)
    # Failed Stage 1 removal must not leave user stuck holding both Stage 1 and Stage 2 simultaneously.
    assert refs["r_s2"] not in charlie.roles

    # Restore permission -> next chat message retries and promotes cleanly.
    monkeypatch.setattr(charlie, "remove_roles", orig_remove)
    await bot.inactivity.update_stage_roles(charlie, charlie.id)
    assert refs["r_s1"] not in charlie.roles and refs["r_s2"] in charlie.roles


async def test_edge_15b_preflight_and_rollback_protect_partial_stage_transitions(e2e_env, monkeypatch, caplog):
    bot, guild, db, refs = e2e_env
    # 1. Pre-flight catches above-bot-hierarchy Stage 1 before calling any Discord REST endpoint.
    high_s1 = guild.add_role(3096, "HighStage1", position=95)
    monkeypatch.setattr(Config, "STAGE_1_ROLE_ID", high_s1.id)
    alice = guild.add_member(111, "alice", roles=[guild.default_role, high_s1])

    rest_calls = {"count": 0}
    orig_alice_add = alice.add_roles
    orig_alice_rem = alice.remove_roles

    async def spy_add(*roles):
        rest_calls["count"] += 1
        return await orig_alice_add(*roles)

    async def spy_rem(*roles):
        rest_calls["count"] += 1
        return await orig_alice_rem(*roles)

    monkeypatch.setattr(alice, "add_roles", spy_add)
    monkeypatch.setattr(alice, "remove_roles", spy_rem)
    await bot.inactivity.update_stage_roles(alice, alice.id)
    assert rest_calls["count"] == 0
    assert high_s1 in alice.roles and refs["r_s2"] not in alice.roles

    # 2. If remove succeeds and companion add_roles(Stage 2) fails, rollback restores Stage 1.
    monkeypatch.setattr(Config, "STAGE_1_ROLE_ID", refs["r_s1"].id)
    bob = guild.add_member(222, "bob", roles=[guild.default_role, refs["r_s1"]])
    orig_bob_add = bob.add_roles

    async def fail_on_stage2(*roles):
        if refs["r_s2"] in roles:
            raise _forbidden("Blocked adding Stage 2")
        return await orig_bob_add(*roles)

    monkeypatch.setattr(bob, "add_roles", fail_on_stage2)
    with caplog.at_level(logging.INFO, logger="ActivityBot"):
        await bot.inactivity.update_stage_roles(bob, bob.id)

    assert refs["r_s1"] in bob.roles and refs["r_s2"] not in bob.roles
    assert (await db.activity.get_user_data(bob.id, guild.id)) is None
    assert any("Rolled back removed" in r.message for r in caplog.records)


async def test_edge_16_manual_stage1_removal_still_clears_orphan_stage2_after_cooldown(e2e_env, monkeypatch):
    bot, guild, db, refs = e2e_env
    charlie = guild.add_member(112, "charlie", roles=[guild.default_role, refs["r_s2"]])
    returned = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(minutes=5)
    await db.activity.update_activity(charlie.id, guild.id)
    await db.activity.set_returned_at(charlie.id, guild.id, returned)

    cog = EventsCog(bot)
    await cog.on_message(FakeMessage(91601, refs["general"], charlie, content="back in chat"))

    assert refs["r_s2"] not in charlie.roles
    row = await db.activity.get_user_data(charlie.id, guild.id)
    assert row["returned_at"] is None


async def test_edge_17_losing_exempt_role_later_unlocks_basic_member_on_next_voice_exit(e2e_env, monkeypatch):
    bot, guild, db, refs = e2e_env
    alice = guild.add_member(111, "alice", roles=[guild.default_role, refs["r_exempt"]])
    bob = guild.add_member(222, "bob")
    # Seed 25 already-accumulated qualified minutes from prior calls.
    await db.voice.start_voice_session(
        alice.id, guild.id, refs["voice1"].id,
        datetime.datetime(2026, 12, 13, 10, 0, tzinfo=datetime.timezone.utc), 2.0, False, None, is_qualified=True
    )
    await db.voice.finalize_voice_session_tx(
        alice.id, guild.id, refs["voice1"].id,
        datetime.datetime(2026, 12, 13, 10, 25, tzinfo=datetime.timezone.utc), 2.0, False, None, True
    )
    assert refs["r_basic"] not in alice.roles

    # Admin removes Exempt role; Alice completes one 2-minute qualified voice call.
    alice.roles.remove(refs["r_exempt"])
    t0 = datetime.datetime(2026, 12, 13, 11, 0, tzinfo=datetime.timezone.utc)
    now_ref = {"t": t0}
    monkeypatch.setattr("iris.services.voice_tracker.utc_now", lambda: now_ref["t"])

    move_member_voice(bob, refs["voice1"])
    b, a = move_member_voice(alice, refs["voice1"])
    await bot.voice_tracker.handle_voice_state_update(alice, b, a)

    now_ref["t"] = t0 + datetime.timedelta(minutes=2)
    b, a = move_member_voice(alice, None)
    await bot.voice_tracker.handle_voice_state_update(alice, b, a)

    assert refs["r_basic"] in alice.roles


async def test_edge_18_main_recovering_from_stage1_updates_both_main_and_alt(e2e_env, monkeypatch):
    bot, guild, _db, refs = e2e_env
    main_u = guild.add_member(100, "main_u", roles=[guild.default_role, refs["r_s1"]])
    alt_u = guild.add_member(200, "alt_u", roles=[guild.default_role, refs["r_s1"]])
    monkeypatch.setattr(Config, "USER_MAPPING", {alt_u.id: main_u.id})

    cog = EventsCog(bot)
    await cog.on_message(FakeMessage(91801, refs["general"], main_u, content="hello again"))

    assert refs["r_s1"] not in main_u.roles and refs["r_s1"] not in alt_u.roles
    assert refs["r_s2"] in main_u.roles and refs["r_s2"] in alt_u.roles


async def test_edge_19_stage2_member_going_inactive_returns_directly_to_stage1_and_clears_returned_at(e2e_env):
    bot, guild, db, refs = e2e_env
    charlie = guild.add_member(112, "charlie", roles=[guild.default_role, refs["r_s2"]])
    old = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(days=Config.STAGE_1_DAYS + 2)
    await db.activity.update_activity(charlie.id, guild.id)
    async with db.pool.acquire() as conn:
        await conn.execute(
            "UPDATE user_activity SET last_active = $1, returned_at = $1 WHERE user_id = $2",
            old.replace(tzinfo=None),
            charlie.id,
        )

    await bot.inactivity.run_inactivity_check([guild])

    assert refs["r_s1"] in charlie.roles
    assert refs["r_s2"] not in charlie.roles
    row = await db.activity.get_user_data(charlie.id, guild.id)
    assert row["returned_at"] is None


# ---------------------------------------------------------------------------
# Feature: Game Presence, Franchise Aliases & Spotify Sessions (20 - 24)
# ---------------------------------------------------------------------------


async def test_edge_20_franchise_subgame_switch_keeps_single_continuous_session(e2e_env, monkeypatch):
    bot, guild, db, _refs = e2e_env
    guild.add_role(4001, "WoW", position=2)
    alice = guild.add_member(111, "alice")

    t0 = datetime.datetime(2026, 12, 13, 20, 0, tzinfo=datetime.timezone.utc)
    now_ref = {"t": t0}
    monkeypatch.setattr("iris.services.game_tracker.utc_now", lambda: now_ref["t"])

    alice.activities = [_act(discord.ActivityType.playing, "World of Warcraft")]
    await bot.tracker.handle_presence_update(
        SimpleNamespace(id=alice.id, bot=False, guild=guild, activities=[]), alice
    )

    now_ref["t"] = t0 + datetime.timedelta(minutes=5)
    alice.activities = [_act(discord.ActivityType.playing, "World of Warcraft Classic")]
    await bot.tracker.handle_presence_update(
        SimpleNamespace(id=alice.id, bot=False, guild=guild, activities=[_act(discord.ActivityType.playing, "World of Warcraft")]),
        alice,
    )
    assert (alice.id, guild.id, "WoW") in bot.tracker.active_sessions

    now_ref["t"] = t0 + datetime.timedelta(minutes=15)
    alice.activities = []
    await bot.tracker.handle_presence_update(
        SimpleNamespace(id=alice.id, bot=False, guild=guild, activities=[_act(discord.ActivityType.playing, "World of Warcraft Classic")]),
        alice,
    )
    players = await db.games.get_all_game_players(guild.id)
    wow_rows = [p for p in players if p["role_name"] == "WoW" and p["user_id"] == alice.id]
    assert len(wow_rows) == 1 and abs(wow_rows[0]["total_minutes"] - 15.0) < 0.1
    role_logs = await db.history.get_role_history(guild.id, limit=10)
    assert sum(1 for r in role_logs if r["role_name"] == "WoW") == 1


async def test_edge_21_closing_game_keeps_concurrent_spotify_session_running(e2e_env, monkeypatch):
    bot, guild, db, _refs = e2e_env
    guild.add_role(4002, "Dota2", position=2)
    alice = guild.add_member(111, "alice")

    t0 = datetime.datetime(2026, 12, 13, 20, 0, tzinfo=datetime.timezone.utc)
    now_ref = {"t": t0}
    monkeypatch.setattr("iris.services.game_tracker.utc_now", lambda: now_ref["t"])

    alice.activities = [
        _act(discord.ActivityType.playing, "Dota 2"),
        _act(discord.ActivityType.listening, "Spotify"),
    ]
    await bot.tracker.handle_presence_update(
        SimpleNamespace(id=alice.id, bot=False, guild=guild, activities=[]), alice
    )

    now_ref["t"] = t0 + datetime.timedelta(minutes=10)
    alice.activities = [_act(discord.ActivityType.listening, "Spotify")]
    await bot.tracker.handle_presence_update(
        SimpleNamespace(
            id=alice.id,
            bot=False,
            guild=guild,
            activities=[
                _act(discord.ActivityType.playing, "Dota 2"),
                _act(discord.ActivityType.listening, "Spotify"),
            ],
        ),
        alice,
    )

    assert (alice.id, guild.id, "Dota2") not in bot.tracker.active_sessions
    assert (alice.id, guild.id, "Spotify") in bot.tracker.active_sessions
    row = await db.activity.get_user_data(alice.id, guild.id)
    assert row is None or row.get("spotify_minutes", 0) == 0


async def test_edge_22_missing_discord_game_role_still_logs_playtime_in_db(e2e_env, monkeypatch):
    bot, guild, db, _refs = e2e_env
    alice = guild.add_member(111, "alice")

    t0 = datetime.datetime(2026, 12, 13, 21, 0, tzinfo=datetime.timezone.utc)
    now_ref = {"t": t0}
    monkeypatch.setattr("iris.services.game_tracker.utc_now", lambda: now_ref["t"])

    alice.activities = [_act(discord.ActivityType.playing, "Stellaris")]
    await bot.tracker.handle_presence_update(
        SimpleNamespace(id=alice.id, bot=False, guild=guild, activities=[]), alice
    )
    now_ref["t"] = t0 + datetime.timedelta(minutes=12)
    alice.activities = []
    await bot.tracker.handle_presence_update(
        SimpleNamespace(id=alice.id, bot=False, guild=guild, activities=[_act(discord.ActivityType.playing, "Stellaris")]),
        alice,
    )

    stats = await db.games.get_game_stats_report(guild.id, "alltime")
    assert any(r["display_name"] == "Stellaris" and abs(r["total_minutes"] - 12.0) < 0.1 for r in stats)


async def test_edge_23_going_invisible_closes_spotify_and_persists_minutes(e2e_env, monkeypatch):
    bot, guild, db, _refs = e2e_env
    alice = guild.add_member(111, "alice")

    t0 = datetime.datetime(2026, 12, 13, 21, 30, tzinfo=datetime.timezone.utc)
    now_ref = {"t": t0}
    monkeypatch.setattr("iris.services.game_tracker.utc_now", lambda: now_ref["t"])

    alice.activities = [_act(discord.ActivityType.listening, "Spotify")]
    await bot.tracker.handle_presence_update(
        SimpleNamespace(id=alice.id, bot=False, guild=guild, activities=[]), alice
    )
    now_ref["t"] = t0 + datetime.timedelta(minutes=18)
    alice.activities = []
    await bot.tracker.handle_presence_update(
        SimpleNamespace(id=alice.id, bot=False, guild=guild, activities=[_act(discord.ActivityType.listening, "Spotify")]),
        alice,
    )

    row = await db.activity.get_user_data(alice.id, guild.id)
    assert row is not None and abs(row["spotify_minutes"] - 18.0) < 0.1


async def test_edge_24_case_insensitive_substring_franchise_maps_and_assigns_role(e2e_env):
    bot, guild, _db, _refs = e2e_env
    r_dota = guild.add_role(4002, "Dota2", position=2)
    alice = guild.add_member(111, "alice")

    alice.activities = [_act(discord.ActivityType.playing, "dOtA Underlords")]
    await bot.tracker.handle_presence_update(
        SimpleNamespace(id=alice.id, bot=False, guild=guild, activities=[]), alice
    )

    assert r_dota in alice.roles
    assert (alice.id, guild.id, "Dota2") in bot.tracker.active_sessions
