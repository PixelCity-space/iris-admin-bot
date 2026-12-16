"""Wave 9 Adversarial E2E Scenarios (01 - 19): Notifications, Activity, Voice & Games."""

import asyncio
import datetime
import io
import json
import shutil
from types import SimpleNamespace

import asyncpg
import discord
from PIL import Image

from iris.config import Config
from iris.discord.cogs.boost import BoostCog
from iris.discord.cogs.events import EventsCog
from iris.discord.cogs.presence import PresenceCog
from iris.services import card_assets
from tests.e2e.fakes import FakeMessage, FakeVoiceState, _not_found, move_member_voice


def _make_png_bytes(color=(30, 120, 200, 255), size=(64, 64)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGBA", size, color).save(buf, format="PNG")
    return buf.getvalue()


def _act(atype: discord.ActivityType, name: str):
    return SimpleNamespace(type=atype, name=name)


def _spotify(title: str):
    return SimpleNamespace(type=discord.ActivityType.listening, name="Spotify", title=title)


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
# Feature 1: Notification safety, templates, and corrupt asset resilience (01 - 04)
# ---------------------------------------------------------------------------


async def test_w9_01_welcome_greeting_suppresses_everyone_mention_injection(e2e_env, monkeypatch):
    bot, guild, _db, refs = e2e_env
    troll = guild.add_member(111, "troll", display_name="@everyone Free Nitro")
    png_bytes = _make_png_bytes()

    monkeypatch.setattr(Config, "WELCOME", {
        **Config.WELCOME,
        "greeting": "Welcome {user.display_name}!",
    })

    async def fake_fetch(url, session=None, use_cache=True):
        return png_bytes

    monkeypatch.setattr(card_assets, "fetch_image", fake_fetch)
    cog = EventsCog(bot)
    await cog.on_member_join(troll)

    assert len(refs["welcome"].messages) == 1
    msg = refs["welcome"].messages[0]
    assert msg.allowed_mentions is not None and msg.allowed_mentions.everyone is False, (
        "Welcome greeting with {user.display_name}='@everyone ...' did not suppress @everyone mass ping"
    )


async def test_w9_02_boost_embed_mode_populates_icons_thumbnail_and_timestamp(e2e_env, monkeypatch):
    bot, guild, _db, refs = e2e_env
    alice = guild.add_member(111, "alice")
    monkeypatch.setattr(Config, "BOOST", {
        **Config.BOOST,
        "mode": "embed",
        "title": "Server Boost!",
        "description": "{user.name} boosted!",
        "header_text": "{user.display_name}",
        "header_icon": "{user.avatar}",
        "footer_text": "{guild.name}",
        "footer_icon": "{guild.icon}",
        "thumbnail": "{user.avatar}",
        "show_timestamp": True,
    })

    cog = BoostCog(bot)
    before = SimpleNamespace(bot=False, premium_since=None)
    alice.premium_since = datetime.datetime.now(datetime.UTC)
    await cog.on_member_update(before, alice)

    assert len(refs["boost"].messages) == 1
    embed = refs["boost"].messages[0].embeds[0]
    assert embed.author.icon_url == alice.display_avatar.url
    assert embed.footer.icon_url == guild.icon.url
    assert embed.thumbnail.url == alice.display_avatar.url
    assert embed.timestamp is not None


async def test_w9_03_welcome_card_uses_custom_ring_color_and_local_background(e2e_env, monkeypatch):
    bot, guild, _db, refs = e2e_env
    bob = guild.add_member(222, "bob")
    png_bytes = _make_png_bytes()

    monkeypatch.setattr(Config, "WELCOME", {
        **Config.WELCOME,
        "avatar_ring_color": "#FF5500",
        "images": ["assets/images/boost_bg.png"],
    })

    async def fake_fetch(url, session=None, use_cache=True):
        return png_bytes

    monkeypatch.setattr(card_assets, "fetch_image", fake_fetch)
    cog = EventsCog(bot)
    await cog.on_member_join(bob)

    assert len(refs["welcome"].messages) == 1
    assert refs["welcome"].messages[0].files[0].filename == "notification.png"


async def test_w9_04_corrupt_zero_byte_local_background_degrades_gracefully(e2e_env, tmp_path, monkeypatch):
    bot, guild, _db, refs = e2e_env
    alice = guild.add_member(111, "alice")
    bad_bg = tmp_path / "empty_bg_w9.png"
    bad_bg.write_bytes(b"")
    png_bytes = _make_png_bytes()

    monkeypatch.setattr(Config, "WELCOME", {
        **Config.WELCOME,
        "images": [str(bad_bg)],
    })

    async def fake_fetch(url, session=None, use_cache=True):
        return png_bytes

    monkeypatch.setattr(card_assets, "fetch_image", fake_fetch)
    cog = EventsCog(bot)
    await cog.on_member_join(alice)

    assert len(refs["welcome"].messages) == 1
    img = Image.open(refs["welcome"].messages[0].files[0].fp)
    assert img.size == (Config.WELCOME["card_width"], Config.WELCOME["card_height"])


# ---------------------------------------------------------------------------
# Feature 2: Message scoring edge inputs, reaction concurrency, and buffer bounds (05 - 09)
# ---------------------------------------------------------------------------


async def test_w9_05_whitespace_and_newline_only_message_earns_zero_activity(e2e_env):
    bot, guild, db, refs = e2e_env
    alice = guild.add_member(111, "alice")
    cog = EventsCog(bot)

    await cog.on_message(FakeMessage(9001, refs["general"], alice, content="   \n\t \n  "))
    assert await db.activity.get_user_data(alice.id, guild.id) is None


async def test_w9_06_reaction_in_thread_under_excluded_parent_is_ignored(e2e_env, monkeypatch):
    bot, guild, db, refs = e2e_env
    alice = guild.add_member(111, "alice")
    bob = guild.add_member(222, "bob")
    excl_thread = guild.add_channel(1099, "excluded-thread", channel_type=discord.ChannelType.public_thread)
    excl_thread.parent_id = refs["excluded"].id
    post = FakeMessage(9002, excl_thread, bob, content="thread msg")
    excl_thread.messages.append(post)

    cog = EventsCog(bot)
    await cog.on_raw_reaction_add(
        SimpleNamespace(guild_id=guild.id, channel_id=excl_thread.id, user_id=alice.id, member=alice, message_id=post.id, emoji="🔥")
    )
    assert await db.activity.get_user_data(alice.id, guild.id) is None


async def test_w9_07_http_tenor_and_uppercase_png_award_single_media_bonus(e2e_env):
    bot, guild, db, refs = e2e_env
    alice = guild.add_member(111, "alice")
    cog = EventsCog(bot)

    await cog.on_message(
        FakeMessage(9003, refs["general"], alice, content="look http://tenor.com/view/cool-123 and https://cdn.example.com/PIC.PNG")
    )
    row = await db.activity.get_user_data(alice.id, guild.id)
    assert row is not None
    assert row["media_count"] == 1
    assert row["points_total"] >= Config.POINTS_MESSAGE_BASE + Config.POINTS_MEDIA_BONUS


async def test_w9_08_concurrent_reactions_to_deleted_uncached_404_deduplicate_fetch_and_credit_both(e2e_env, monkeypatch):
    bot, guild, db, refs = e2e_env
    alice = guild.add_member(111, "alice")
    bob = guild.add_member(222, "bob")

    fetch_calls = {"count": 0}

    async def fetch_404(mid):
        fetch_calls["count"] += 1
        await asyncio.sleep(0.01)
        raise _not_found("Unknown Message")

    monkeypatch.setattr(refs["general"], "fetch_message", fetch_404)
    cog = EventsCog(bot)
    await asyncio.gather(
        cog.on_raw_reaction_add(SimpleNamespace(guild_id=guild.id, channel_id=refs["general"].id, user_id=alice.id, member=alice, message_id=99999, emoji="👍")),
        cog.on_raw_reaction_add(SimpleNamespace(guild_id=guild.id, channel_id=refs["general"].id, user_id=bob.id, member=bob, message_id=99999, emoji="❤️")),
    )

    assert fetch_calls["count"] == 1
    assert (await db.activity.get_user_data(alice.id, guild.id))["reaction_count"] == 1
    assert (await db.activity.get_user_data(bob.id, guild.id))["reaction_count"] == 1


async def test_w9_09_buffer_evicts_oldest_entries_when_repeated_db_outages_exceed_max(e2e_env, monkeypatch):
    bot, guild, db, refs = e2e_env
    buf = bot.activity_tracker.buffer
    buf.enabled = True
    try:
        now = datetime.datetime(2026, 6, 1, 12, 0, tzinfo=datetime.UTC)
        for uid in range(1, 5015):
            buf.enqueue_activity(
                user_id=uid,
                guild_id=guild.id,
                channel_id=refs["general"].id,
                now=now,
                joined_at=now,
                msg_inc=1,
                points_inc=1.0,
            )

        async def fail_flush(*_a, **_kw):
            raise asyncpg.PostgresConnectionError("outage")

        monkeypatch.setattr(db.activity, "flush_activity_batch", fail_flush)
        await buf.flush()
        assert len(buf.user_updates) <= 5000
        assert len(buf.daily_updates) <= 5000
    finally:
        buf.enabled = False


# ---------------------------------------------------------------------------
# Feature 3: Voice transitions, video-only bonuses, and multi-account overlaps (10 - 14)
# ---------------------------------------------------------------------------


async def test_w9_10_streaming_user_switching_between_populated_voice_rooms_splits_streams_and_overlaps(e2e_env, monkeypatch):
    bot, guild, db, refs = e2e_env
    alice = guild.add_member(111, "alice")
    peer_a = guild.add_member(222, "peer_a")
    peer_b = guild.add_member(333, "peer_b")

    t = {"now": datetime.datetime(2026, 6, 1, 12, 0, 0, tzinfo=datetime.UTC)}
    monkeypatch.setattr("iris.services.voice_tracker.utc_now", lambda: t["now"])
    monkeypatch.setattr("iris.db.repositories.voice.utc_now", lambda: t["now"])
    monkeypatch.setattr("iris.db.repositories.voice.utc_today", lambda: t["now"].date())

    cog = EventsCog(bot)
    for m, ch, strm in [(peer_a, refs["voice1"], False), (peer_b, refs["voice2"], False), (alice, refs["voice1"], True)]:
        b, a = move_member_voice(m, ch, self_stream=strm)
        await cog.on_voice_state_update(m, b, a)

    t["now"] += datetime.timedelta(minutes=10)
    b_sw, a_sw = move_member_voice(alice, refs["voice2"], self_stream=True)
    await cog.on_voice_state_update(alice, b_sw, a_sw)
    assert bot.voice_tracker.active_sessions[(guild.id, peer_a.id)].multiplier == 0
    assert bot.voice_tracker.active_sessions[(guild.id, peer_b.id)].multiplier == Config.POINTS_VOICE

    t["now"] += datetime.timedelta(minutes=5)
    for m in (alice, peer_a, peer_b):
        b_out, a_out = move_member_voice(m, None)
        await cog.on_voice_state_update(m, b_out, a_out)

    row_a = await db.activity.get_user_data(alice.id, guild.id)
    assert row_a is not None and abs(row_a["stream_minutes"] - 15.0) < 0.05
    async with db.pool.acquire() as conn:
        ov = await conn.fetch("SELECT user_id2, overlap_minutes FROM voice_overlaps WHERE user_id1 = $1 AND guild_id = $2", alice.id, guild.id)
    ov_map = {r["user_id2"]: r["overlap_minutes"] for r in ov}
    assert abs(ov_map[peer_a.id] - 10.0) < 0.05
    assert abs(ov_map[peer_b.id] - 5.0) < 0.05


async def test_w9_11_self_unmuting_while_server_muted_keeps_muted_tier_and_zero_qualification(e2e_env, monkeypatch):
    bot, guild, db, refs = e2e_env
    bob = guild.add_member(222, "bob")
    peer = guild.add_member(333, "peer")

    t = {"now": datetime.datetime(2026, 6, 1, 12, 0, 0, tzinfo=datetime.UTC)}
    monkeypatch.setattr("iris.services.voice_tracker.utc_now", lambda: t["now"])
    monkeypatch.setattr("iris.db.repositories.voice.utc_now", lambda: t["now"])
    monkeypatch.setattr("iris.db.repositories.voice.utc_today", lambda: t["now"].date())

    cog = EventsCog(bot)
    b_p, a_p = move_member_voice(peer, refs["voice1"])
    await cog.on_voice_state_update(peer, b_p, a_p)

    # Bob is both self-muted and server-muted, then clears self_mute while still server-muted.
    b_b = FakeVoiceState(channel=None)
    a_b = FakeVoiceState(channel=refs["voice1"], self_mute=True, mute=True)
    bob.voice = a_b
    refs["voice1"].voice_members.append(bob)
    await cog.on_voice_state_update(bob, b_b, a_b)

    a_b2 = FakeVoiceState(channel=refs["voice1"], self_mute=False, mute=True)
    bob.voice = a_b2
    await cog.on_voice_state_update(bob, a_b, a_b2)

    t["now"] += datetime.timedelta(minutes=20)
    b_out, a_out = move_member_voice(bob, None)
    await cog.on_voice_state_update(bob, b_out, a_out)

    row = await db.activity.get_user_data(bob.id, guild.id)
    assert row is not None
    assert abs(row["points_total"] - 20.0) < 0.05  # 1 pt/min muted tier
    assert row["qualified_voice_minutes"] == 0.0
    assert refs["r_basic"] not in bob.roles


async def test_w9_12_camera_only_without_stream_earns_video_bonus_and_zero_stream_minutes(e2e_env, monkeypatch):
    bot, guild, db, refs = e2e_env
    alice = guild.add_member(111, "alice")
    bob = guild.add_member(222, "bob")

    t = {"now": datetime.datetime(2026, 6, 1, 12, 0, 0, tzinfo=datetime.UTC)}
    monkeypatch.setattr("iris.services.voice_tracker.utc_now", lambda: t["now"])
    monkeypatch.setattr("iris.db.repositories.voice.utc_now", lambda: t["now"])
    monkeypatch.setattr("iris.db.repositories.voice.utc_today", lambda: t["now"].date())

    cog = EventsCog(bot)
    b_b, a_b = move_member_voice(bob, refs["voice1"])
    await cog.on_voice_state_update(bob, b_b, a_b)
    b_a, a_a = move_member_voice(alice, refs["voice1"], self_video=True, self_stream=False)
    await cog.on_voice_state_update(alice, b_a, a_a)

    t["now"] += datetime.timedelta(minutes=10)
    b_out, a_out = move_member_voice(alice, None)
    await cog.on_voice_state_update(alice, b_out, a_out)

    row = await db.activity.get_user_data(alice.id, guild.id)
    assert row is not None
    assert abs(row["points_total"] - (Config.POINTS_VOICE + Config.POINTS_VIDEO_BONUS) * 10.0) < 0.05
    assert row["stream_minutes"] == 0.0


async def test_w9_13_main_and_alt_both_in_same_voice_call_with_peer_preserve_exact_overlap(e2e_env, monkeypatch):
    bot, guild, db, refs = e2e_env
    main = guild.add_member(111, "alice_main")
    alt = guild.add_member(112, "alice_alt")
    bob = guild.add_member(222, "bob")
    monkeypatch.setattr(Config, "USER_MAPPING", {alt.id: main.id})

    t = {"now": datetime.datetime(2026, 6, 1, 12, 0, 0, tzinfo=datetime.UTC)}
    monkeypatch.setattr("iris.services.voice_tracker.utc_now", lambda: t["now"])
    monkeypatch.setattr("iris.db.repositories.voice.utc_now", lambda: t["now"])
    monkeypatch.setattr("iris.db.repositories.voice.utc_today", lambda: t["now"].date())

    cog = EventsCog(bot)
    for m in (bob, main, alt):
        b, a = move_member_voice(m, refs["voice1"])
        await cog.on_voice_state_update(m, b, a)

    t["now"] += datetime.timedelta(minutes=15)
    b_m, a_m = move_member_voice(main, None)
    await cog.on_voice_state_update(main, b_m, a_m)

    t["now"] += datetime.timedelta(minutes=10)
    b_a, a_a = move_member_voice(alt, None)
    await cog.on_voice_state_update(alt, b_a, a_a)

    row = await db.activity.get_user_data(main.id, guild.id)
    assert row is not None and abs(row["voice_minutes"] - 25.0) < 0.05
    async with db.pool.acquire() as conn:
        ov = await conn.fetchval(
            "SELECT SUM(overlap_minutes) FROM voice_overlaps WHERE user_id1 = $1 AND user_id2 = $2 AND guild_id = $3",
            main.id, bob.id, guild.id,
        )
    assert ov is not None and abs(ov - 25.0) < 0.05


async def test_w9_14_rejoining_voice_after_earning_basic_member_skips_redundant_award_check(e2e_env, monkeypatch):
    bot, guild, db, refs = e2e_env
    alice = guild.add_member(111, "alice")
    bob = guild.add_member(222, "bob")

    t = {"now": datetime.datetime(2026, 6, 1, 12, 0, 0, tzinfo=datetime.UTC)}
    monkeypatch.setattr("iris.services.voice_tracker.utc_now", lambda: t["now"])
    monkeypatch.setattr("iris.db.repositories.voice.utc_now", lambda: t["now"])
    monkeypatch.setattr("iris.db.repositories.voice.utc_today", lambda: t["now"].date())

    cog = EventsCog(bot)
    b_b, a_b = move_member_voice(bob, refs["voice1"])
    await cog.on_voice_state_update(bob, b_b, a_b)
    b_a, a_a = move_member_voice(alice, refs["voice1"])
    await cog.on_voice_state_update(alice, b_a, a_a)

    t["now"] += datetime.timedelta(minutes=16)
    b_a2, a_a2 = move_member_voice(alice, None)
    await cog.on_voice_state_update(alice, b_a2, a_a2)
    assert refs["r_basic"] in alice.roles

    award_calls = {"count": 0}

    async def spy_award(*_a, **_kw):
        award_calls["count"] += 1

    monkeypatch.setattr(bot.inactivity, "check_basic_member_award", spy_award)
    t["now"] += datetime.timedelta(seconds=10)
    b_a3, a_a3 = move_member_voice(alice, refs["voice1"])
    await cog.on_voice_state_update(alice, b_a3, a_a3)
    t["now"] += datetime.timedelta(minutes=5)
    b_a4, a_a4 = move_member_voice(alice, None)
    await cog.on_voice_state_update(alice, b_a4, a_a4)
    assert award_calls["count"] == 0


# ---------------------------------------------------------------------------
# Feature 4: Game midnight attribution, concurrent games, and presence edge cases (15 - 19)
# ---------------------------------------------------------------------------


async def test_w9_15_game_session_crossing_utc_midnight_attributes_full_30m_to_end_date(e2e_env, monkeypatch):
    bot, guild, db, _refs = e2e_env
    alice = guild.add_member(111, "alice")
    t = {"now": datetime.datetime(2026, 6, 1, 23, 50, 0, tzinfo=datetime.UTC)}
    monkeypatch.setattr("iris.services.game_tracker.utc_now", lambda: t["now"])
    monkeypatch.setattr("iris.db.repositories.games.utc_now", lambda: t["now"])
    monkeypatch.setattr("iris.db.repositories.games.utc_today", lambda: t["now"].date())

    cog = EventsCog(bot)
    b1 = SimpleNamespace(id=alice.id, bot=False, guild=guild, activities=[])
    alice.activities = [_act(discord.ActivityType.playing, "Stellaris")]
    await cog.on_presence_update(b1, alice)

    t["now"] = datetime.datetime(2026, 6, 2, 0, 20, 0, tzinfo=datetime.UTC)
    b2 = SimpleNamespace(id=alice.id, bot=False, guild=guild, activities=list(alice.activities))
    alice.activities = []
    await cog.on_presence_update(b2, alice)

    stats = await db.elites.get_user_weekly_elite_stats(alice.id, guild.id, datetime.date(2026, 6, 2), datetime.date(2026, 6, 2))
    assert stats["gamer_variety"] == 1


async def test_w9_16_two_games_plus_spotify_and_custom_status_presence_stats(e2e_env, monkeypatch):
    bot, guild, _db, _refs = e2e_env
    bob = guild.add_member(222, "bob")
    cog = EventsCog(bot)

    b1 = SimpleNamespace(id=bob.id, bot=False, guild=guild, activities=[])
    bob.activities = [
        _spotify("Track 1"),
        SimpleNamespace(type=discord.ActivityType.custom, name="Chilling"),
        _act(discord.ActivityType.playing, "World of Warcraft"),
        _act(discord.ActivityType.playing, "Dota 2"),
    ]
    await cog.on_presence_update(b1, bob)

    monkeypatch.setattr(Config, "PRESENCE_ROTATION", ["stats"])
    monkeypatch.setattr("iris.discord.cogs.presence.random.choice", lambda seq: "players" if "players" in seq else seq[0])
    pres = PresenceCog(bot)
    await pres.presence_task.coro(pres)
    active_games = {game for (_mid, _gid, game) in bot.tracker.active_sessions if game != "Spotify"}
    assert active_games == {"WoW", "Dota2"}
    assert bot.presence_history[0].name.startswith("1 ")


async def test_w9_17_deleted_game_role_mid_session_still_persists_playtime_on_exit(e2e_env, monkeypatch):
    bot, guild, db, _refs = e2e_env
    r_stel = guild.add_role(3150, "Stellaris")
    alice = guild.add_member(111, "alice")

    t = {"now": datetime.datetime(2026, 6, 1, 12, 0, 0, tzinfo=datetime.UTC)}
    monkeypatch.setattr("iris.services.game_tracker.utc_now", lambda: t["now"])
    monkeypatch.setattr("iris.db.repositories.games.utc_now", lambda: t["now"])
    monkeypatch.setattr("iris.db.repositories.games.utc_today", lambda: t["now"].date())

    cog = EventsCog(bot)
    b1 = SimpleNamespace(id=alice.id, bot=False, guild=guild, activities=[])
    alice.activities = [_act(discord.ActivityType.playing, "Stellaris")]
    await cog.on_presence_update(b1, alice)
    assert r_stel in alice.roles

    # Admin deletes role mid-session.
    guild.roles.remove(r_stel)
    alice.roles.remove(r_stel)

    t["now"] += datetime.timedelta(minutes=20)
    b2 = SimpleNamespace(id=alice.id, bot=False, guild=guild, activities=list(alice.activities))
    alice.activities = []
    await cog.on_presence_update(b2, alice)

    stats = await db.games.get_game_stats_report(guild.id, "alltime")
    assert len(stats) == 1 and abs(stats[0]["total_minutes"] - 20.0) < 0.05


async def test_w9_18_config_reload_adding_default_game_updates_compiled_regex_cache(e2e_env, tmp_path, monkeypatch):
    bot, guild, _db, _refs = e2e_env
    r_val = guild.add_role(3151, "Valheim")
    alice = guild.add_member(111, "alice")
    _prepare_temp_configs(tmp_path, guild.id)

    snap = Config._snapshot_domain_attrs()
    orig_dir = Config.CONFIG_DIR
    try:
        monkeypatch.setattr(Config, "CONFIG_DIR", str(tmp_path))
        monkeypatch.setattr(Config, "TOKEN", "test-token")
        monkeypatch.setattr(Config, "DATABASE_URL", "postgresql://test/test")

        cog = EventsCog(bot)
        b0 = SimpleNamespace(id=alice.id, bot=False, guild=guild, activities=[])
        alice.activities = [_act(discord.ActivityType.playing, "Dota 2")]
        await cog.on_presence_update(b0, alice)  # primes _default_games_src

        bot_path = tmp_path / "bot.json"
        bot_data = json.loads(bot_path.read_text(encoding="utf-8"))
        bot_data["ui"]["default_games"] = {"Dota": "Dota2", "Valheim": "Valheim"}
        bot_path.write_text(json.dumps(bot_data, ensure_ascii=False), encoding="utf-8")
        Config.reload()

        b1 = SimpleNamespace(id=alice.id, bot=False, guild=guild, activities=list(alice.activities))
        alice.activities = [_act(discord.ActivityType.playing, "Valheim Dedicated")]
        await cog.on_presence_update(b1, alice)
        assert r_val in alice.roles
    finally:
        Config.CONFIG_DIR = orig_dir
        for k, v in snap.items():
            setattr(Config, k, v)


async def test_w9_19_empty_presence_rotation_sets_default_watching_without_zero_division(e2e_env, monkeypatch):
    bot, _guild, _db, _refs = e2e_env
    monkeypatch.setattr(Config, "PRESENCE_ROTATION", [])
    pres = PresenceCog(bot)
    await pres.presence_task.coro(pres)
    assert len(bot.presence_history) == 1
    assert bot.presence_history[0].type == discord.ActivityType.watching
