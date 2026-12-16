"""Wave 7 Adversarial E2E Scenarios (19 - 45): Stats, Elites, Notifications, Logging, Panels, Analytics, Export & Config."""

import asyncio
import datetime
import io
import json
import shutil
from types import SimpleNamespace

import discord
from PIL import Image

from iris.config import Config, Messages
from iris.discord.cogs.admin import AdminCog
from iris.discord.cogs.analytics import AnalyticsCog
from iris.discord.cogs.archive import ArchiveCog
from iris.discord.cogs.boost import BoostCog
from iris.discord.cogs.elites import ElitesCog
from iris.discord.cogs.events import EventsCog
from iris.discord.cogs.export import ExportCog
from iris.discord.cogs.logging import LoggingCog
from iris.discord.cogs.reaction_roles import ReactionRolesCog
from iris.discord.cogs.stats import StatsCog
from iris.services import card_assets
from iris.ui.panels import build_reaction_role_panel_view
from tests.e2e.fakes import FakeGuild, FakeInteraction, FakeMessage, _not_found, move_member_voice


def _walk_components(items):
    out = []
    for item in items:
        out.append(item)
        children = getattr(item, "children", None)
        if children:
            out.extend(_walk_components(children))
    return out


def _log_card_texts(msg: FakeMessage) -> list[str]:
    assert msg.view is not None and not msg.embeds
    container = msg.view.children[0]
    texts: list[str] = []
    for item in container.children:
        if isinstance(item, discord.ui.TextDisplay):
            texts.append(item.content)
        elif isinstance(item, discord.ui.Section):
            for child in item.children:
                if isinstance(child, discord.ui.TextDisplay):
                    texts.append(child.content)
    return texts


def _make_png_bytes(color=(40, 140, 220, 255), size=(64, 64)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGBA", size, color).save(buf, format="PNG")
    return buf.getvalue()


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
# Feature 5: Leaderboards (/top), profiles (/me), and Components V2 (19 - 23)
# ---------------------------------------------------------------------------


async def test_w7_19_clicking_timeframe_on_me_card_transitions_cleanly_without_stale_chart_attachment(e2e_env):
    bot, guild, db, refs = e2e_env
    alice = guild.add_member(111, "alice")
    await db.activity.record_message_activity(alice.id, guild.id, refs["general"].id, points=50.0)

    stats_cog = StatsCog(bot)
    inter_me = FakeInteraction(guild, alice)
    await stats_cog.me.callback(stats_cog, inter_me)
    assert len(inter_me.replies) == 1
    assert inter_me.replies[0]["file"] is not None

    # Click the "Weekly" button rendered directly on /me (custom_id="top:me:weekly").
    inter_btn = FakeInteraction(
        guild,
        alice,
        interaction_type=discord.InteractionType.component,
        data={"custom_id": "top:me:weekly"},
    )
    await stats_cog.on_interaction(inter_btn)
    assert len(inter_btn.edits) == 1
    assert inter_btn.edits[0]["view"] is not None
    assert inter_btn.edits[0]["attachments"] == [], (
        "Transitioning from /me (which has chart.png attached) to leaderboard left stale attachments instead of clearing them"
    )


async def test_w7_20_my_rank_from_top_weekly_with_only_older_activity_renders_valid_profile(e2e_env, monkeypatch):
    bot, guild, db, refs = e2e_env
    bob = guild.add_member(222, "bob")

    old_dt = datetime.datetime.now(datetime.UTC) - datetime.timedelta(days=14)
    monkeypatch.setattr("iris.db.repositories.activity.utc_now", lambda: old_dt)
    monkeypatch.setattr("iris.db.repositories.activity.utc_today", lambda: old_dt.date())
    await db.activity.record_message_activity(bob.id, guild.id, refs["general"].id, points=400.0)

    stats_cog = StatsCog(bot)
    inter_top = FakeInteraction(guild, bob)
    await stats_cog.top.callback(stats_cog, inter_top, timeframe="weekly")
    top_text = "\n".join(getattr(c, "content", "") for c in _walk_components(inter_top.replies[0]["view"].children))
    assert Messages.LB_EMPTY in top_text

    inter_show = FakeInteraction(
        guild,
        bob,
        interaction_type=discord.InteractionType.component,
        data={"custom_id": "top:weekly:show_me"},
    )
    await stats_cog.on_interaction(inter_show)
    assert len(inter_show.replies) == 1
    profile_text = "\n".join(getattr(c, "content", "") for c in _walk_components(inter_show.replies[0]["view"].children))
    assert "#1." in profile_text
    assert "400.00" in profile_text


async def test_w7_21_expired_top_interaction_fails_safely_without_unhandled_exception(e2e_env, monkeypatch):
    bot, guild, db, refs = e2e_env
    alice = guild.add_member(111, "alice")
    await db.activity.record_message_activity(alice.id, guild.id, refs["general"].id, points=25.0)

    stats_cog = StatsCog(bot)
    inter_stale = FakeInteraction(
        guild,
        alice,
        interaction_type=discord.InteractionType.component,
        data={"custom_id": "top:alltime:monthly"},
    )

    async def raise_expired(*_args, **_kwargs):
        raise _not_found("Unknown interaction")

    monkeypatch.setattr(inter_stale.response, "edit_message", raise_expired)
    await stats_cog.on_interaction(inter_stale)


async def test_w7_22_alt_runs_top_after_main_departed_renders_cleanly(e2e_env, monkeypatch):
    bot, guild, db, refs = e2e_env
    main = guild.add_member(111, "alice_main")
    alt = guild.add_member(112, "alice_alt")
    bob = guild.add_member(222, "bob")
    monkeypatch.setattr(Config, "USER_MAPPING", {alt.id: main.id})

    await db.activity.record_message_activity(main.id, guild.id, refs["general"].id, points=300.0)
    await db.activity.record_message_activity(bob.id, guild.id, refs["general"].id, points=100.0)
    guild.members.remove(main)

    stats_cog = StatsCog(bot)
    inter = FakeInteraction(guild, alt)
    await stats_cog.top.callback(stats_cog, inter, timeframe="alltime")
    top_text = "\n".join(getattr(c, "content", "") for c in _walk_components(inter.replies[0]["view"].children))
    assert Messages.LB_UNKNOWN_USER.format(id=main.id) in top_text
    assert bob.mention in top_text


async def test_w7_23_tied_points_display_consistent_ranks_between_me_and_top(e2e_env):
    bot, guild, db, refs = e2e_env
    alice = guild.add_member(111, "alice")
    bob = guild.add_member(222, "bob")
    carol = guild.add_member(333, "carol")

    await db.activity.record_message_activity(alice.id, guild.id, refs["general"].id, points=120.0)
    await db.activity.record_message_activity(bob.id, guild.id, refs["general"].id, points=120.0)
    await db.activity.record_message_activity(carol.id, guild.id, refs["general"].id, points=80.0)

    stats_cog = StatsCog(bot)
    ranks = {}
    for m in (alice, bob, carol):
        inter = FakeInteraction(guild, m)
        await stats_cog.me.callback(stats_cog, inter)
        ranks[m.id] = "\n".join(getattr(c, "content", "") for c in _walk_components(inter.replies[0]["view"].children))

    assert "#1." in ranks[alice.id]
    assert "#1." in ranks[bob.id]
    assert "#3." in ranks[carol.id]

    inter_top = FakeInteraction(guild, alice)
    await stats_cog.top.callback(stats_cog, inter_top, timeframe="alltime")
    top_text = "\n".join(getattr(c, "content", "") for c in _walk_components(inter_top.replies[0]["view"].children))
    assert alice.mention in top_text and bob.mention in top_text and carol.mention in top_text


# ---------------------------------------------------------------------------
# Feature 6: Weekly Elites and Hall of Fame (24 - 27)
# ---------------------------------------------------------------------------


async def test_w7_24_monday_morning_elites_command_before_and_after_rollover_task(e2e_env, monkeypatch):
    bot, guild, db, refs = e2e_env
    alice = guild.add_member(111, "alice")
    bob = guild.add_member(222, "bob")
    r_mem = guild.add_role(4005, "Meme Lord")
    monkeypatch.setattr(Config, "ELITE_ROLES", {
        "spotify": {"name": "Spotify King", "color": "0x1DB954", "role_id": 0},
        "godgamer": {"name": "Godgamer", "color": "0x9B59B6", "role_id": 0},
        "variety": {"name": "Variety King", "color": "0x3498DB", "role_id": 0},
        "streamer": {"name": "Streamer", "color": "0x9146FF", "role_id": 0},
        "media": {"name": "Meme Lord", "color": "0xF1C40F", "role_id": r_mem.id},
        "hall_of_fame": {"name": "GOAT", "color": "0xE74C3C", "role_id": 0},
    })

    # Seed activity on Sunday (previous week) won by Alice, and prior win by Bob two weeks ago.
    sunday = datetime.date(2026, 6, 7)
    monday_0010 = datetime.datetime(2026, 6, 8, 0, 10, 0, tzinfo=datetime.UTC)
    await bob.add_roles(r_mem)
    await db.elites.log_elite_wins_batch([(bob.id, guild.id, "media", datetime.date(2026, 6, 1))])
    monkeypatch.setattr("iris.db.repositories.activity.utc_now", lambda: datetime.datetime(2026, 6, 7, 18, 0, tzinfo=datetime.UTC))
    monkeypatch.setattr("iris.db.repositories.activity.utc_today", lambda: sunday)
    await db.activity.record_message_activity(alice.id, guild.id, refs["general"].id, points=10.0, has_media=True)

    monkeypatch.setattr("iris.discord.cogs.elites.utc_now", lambda: monday_0010)
    monkeypatch.setattr("iris.services.elites.utc_now", lambda: monday_0010)
    monkeypatch.setattr("iris.ui.spotlight.utc_now", lambda: monday_0010)

    elites_cog = ElitesCog(bot)
    inter = FakeInteraction(guild, alice)
    await elites_cog.elites.callback(elites_cog, inter)
    txt = "\n".join(getattr(c, "content", "") for c in _walk_components(inter.replies[0]["view"].children))
    assert Messages.ELITE_NO_WEEKLY_DATA in txt

    await elites_cog.service.run_weekly_elites(guild, now=monday_0010)
    assert r_mem in alice.roles and r_mem not in bob.roles


async def test_w7_25_tied_category_leaders_show_tie_tag_and_skip_excluded_member(e2e_env, monkeypatch):
    bot, guild, db, refs = e2e_env
    alice = guild.add_member(111, "alice")
    bob = guild.add_member(222, "bob")
    eve = guild.add_member(333, "eve_mod", roles=[guild.default_role, refs["r_s1"]])  # ELITE_EXCLUDE_ROLE_ID = r_s1

    wed = datetime.datetime(2026, 6, 3, 14, 0, 0, tzinfo=datetime.UTC)
    monkeypatch.setattr("iris.db.repositories.activity.utc_now", lambda: wed)
    monkeypatch.setattr("iris.db.repositories.activity.utc_today", lambda: wed.date())
    monkeypatch.setattr("iris.discord.cogs.elites.utc_now", lambda: wed)
    monkeypatch.setattr("iris.services.elites.utc_now", lambda: wed)
    monkeypatch.setattr("iris.ui.spotlight.utc_now", lambda: wed)

    for _ in range(5):
        await db.activity.record_message_activity(alice.id, guild.id, refs["general"].id, points=10.0, has_media=True)
        await db.activity.record_message_activity(bob.id, guild.id, refs["general"].id, points=2.0, has_media=True)
    for _ in range(10):
        await db.activity.record_message_activity(eve.id, guild.id, refs["general"].id, points=5.0, has_media=True)

    elites_cog = ElitesCog(bot)
    inter = FakeInteraction(guild, bob)
    await elites_cog.elites.callback(elites_cog, inter)
    txt = "\n".join(getattr(c, "content", "") for c in _walk_components(inter.replies[0]["view"].children))
    assert "eve_mod" not in txt
    assert "alice" in txt
    assert Messages.WEEKLY_TIE_TAG in txt


async def test_w7_26_fifth_win_with_hall_of_fame_disabled_records_win_cleanly(e2e_env, monkeypatch):
    bot, guild, db, refs = e2e_env
    alice = guild.add_member(111, "alice")
    r_mem = guild.add_role(4005, "Meme Lord")
    monkeypatch.setattr(Config, "ELITE_ROLES", {
        "spotify": {"name": "Spotify King", "color": "0x1DB954", "role_id": 0, "enabled": False},
        "godgamer": {"name": "Godgamer", "color": "0x9B59B6", "role_id": 0, "enabled": False},
        "variety": {"name": "Variety King", "color": "0x3498DB", "role_id": 0, "enabled": False},
        "streamer": {"name": "Streamer", "color": "0x9146FF", "role_id": 0, "enabled": False},
        "media": {"name": "Meme Lord", "color": "0xF1C40F", "role_id": r_mem.id, "enabled": True},
        "hall_of_fame": {"name": "GOAT", "color": "0xE74C3C", "role_id": 0, "enabled": False},
    })
    for i in range(4):
        await db.elites.log_elite_wins_batch([(alice.id, guild.id, "media", datetime.date(2026, 5, 4 + i * 7))])

    sunday = datetime.date(2026, 6, 7)
    monday = datetime.datetime(2026, 6, 8, 1, 0, 0, tzinfo=datetime.UTC)
    monkeypatch.setattr("iris.db.repositories.activity.utc_now", lambda: datetime.datetime(2026, 6, 7, 15, 0, tzinfo=datetime.UTC))
    monkeypatch.setattr("iris.db.repositories.activity.utc_today", lambda: sunday)
    await db.activity.record_message_activity(alice.id, guild.id, refs["general"].id, points=5.0, has_media=True)

    elites_cog = ElitesCog(bot)
    await elites_cog.service.run_weekly_elites(guild, now=monday)
    wins = await db.elites.get_elite_wins(alice.id, guild.id)
    assert wins["media"] == 5
    assert r_mem in alice.roles


async def test_w7_27_role_hierarchy_forbidden_on_one_elite_does_not_abort_other_categories(e2e_env, monkeypatch):
    bot, guild, db, refs = e2e_env
    alice = guild.add_member(111, "alice")
    bob = guild.add_member(222, "bob")
    # High streamer role above bot's top role (position 50).
    r_stream_high = guild.add_role(4004, "Streamer", position=80)
    r_mem = guild.add_role(4005, "Meme Lord", position=2)
    monkeypatch.setattr(Config, "ELITE_ROLES", {
        "spotify": {"name": "Spotify King", "color": "0x1DB954", "role_id": 0, "enabled": False},
        "godgamer": {"name": "Godgamer", "color": "0x9B59B6", "role_id": 0, "enabled": False},
        "variety": {"name": "Variety King", "color": "0x3498DB", "role_id": 0, "enabled": False},
        "streamer": {"name": "Streamer", "color": "0x9146FF", "role_id": r_stream_high.id, "enabled": True},
        "media": {"name": "Meme Lord", "color": "0xF1C40F", "role_id": r_mem.id, "enabled": True},
        "hall_of_fame": {"name": "GOAT", "color": "0xE74C3C", "role_id": 0, "enabled": False},
    })

    sunday = datetime.date(2026, 6, 7)
    monday = datetime.datetime(2026, 6, 8, 1, 0, 0, tzinfo=datetime.UTC)
    monkeypatch.setattr("iris.db.repositories.activity.utc_now", lambda: datetime.datetime(2026, 6, 7, 15, 0, tzinfo=datetime.UTC))
    monkeypatch.setattr("iris.db.repositories.activity.utc_today", lambda: sunday)
    monkeypatch.setattr("iris.db.repositories.voice.utc_now", lambda: datetime.datetime(2026, 6, 7, 15, 0, tzinfo=datetime.UTC))
    monkeypatch.setattr("iris.db.repositories.voice.utc_today", lambda: sunday)

    await db.activity.record_message_activity(bob.id, guild.id, refs["general"].id, points=5.0, has_media=True)
    await db.activity.add_voice_minutes(alice.id, guild.id, refs["voice1"].id, 60.0, multiplier=4.0, is_streaming=True)

    elites_cog = ElitesCog(bot)
    await elites_cog.service.run_weekly_elites(guild, now=monday)
    assert r_mem in bob.roles
    assert r_stream_high not in alice.roles


# ---------------------------------------------------------------------------
# Feature 7: Welcome, leave, and boost notifications (28 - 31)
# ---------------------------------------------------------------------------


async def test_w7_28_repeat_boost_tier_up_system_message_triggers_notification(e2e_env, monkeypatch):
    bot, guild, _db, refs = e2e_env
    alice = guild.add_member(111, "alice")
    alice.premium_since = datetime.datetime(2026, 4, 1, tzinfo=datetime.UTC)

    png_bytes = _make_png_bytes()

    async def fake_fetch(url, session=None, use_cache=True):
        return png_bytes

    monkeypatch.setattr(card_assets, "fetch_image", fake_fetch)
    boost_cog = BoostCog(bot)
    sys_msg = FakeMessage(7100, refs["general"], alice, content="", msg_type=discord.MessageType.premium_guild_tier_2)
    await boost_cog.on_message(sys_msg)

    assert len(refs["boost"].messages) == 1
    assert refs["boost"].messages[0].files[0].filename == "notification.png"


async def test_w7_29_welcome_card_renders_default_avatar_and_emoji_cjk_display_name(e2e_env, monkeypatch):
    bot, guild, db, refs = e2e_env
    charlie = guild.add_member(333, "charlie", display_name="🔥 テストユーザー 🚀")
    png_bytes = _make_png_bytes()

    async def fake_fetch(url, session=None, use_cache=True):
        return png_bytes

    monkeypatch.setattr(card_assets, "fetch_image", fake_fetch)
    events_cog = EventsCog(bot)
    await events_cog.on_member_join(charlie)

    assert len(refs["welcome"].messages) == 1
    assert refs["welcome"].messages[0].files[0].filename == "notification.png"
    logs = await db.history.get_membership_logs(guild.id, limit=10)
    assert len(logs) == 1 and logs[0]["action"] == "JOIN"


async def test_w7_30_remote_background_timeout_degrades_to_solid_welcome_card(e2e_env, monkeypatch):
    bot, guild, _db, refs = e2e_env
    alice = guild.add_member(111, "alice")
    png_bytes = _make_png_bytes()

    monkeypatch.setattr(Config, "WELCOME", {
        **Config.WELCOME,
        "images": ["https://slow.invalid/timeout_bg_w7.png"],
    })

    async def fake_fetch(url, session=None, use_cache=True):
        if "timeout_bg_w7" in url:
            return None  # Mirrors fetch_image timeout behavior cleanly.
        return png_bytes

    monkeypatch.setattr(card_assets, "fetch_image", fake_fetch)
    events_cog = EventsCog(bot)
    await events_cog.on_member_join(alice)

    assert len(refs["welcome"].messages) == 1
    assert refs["welcome"].messages[0].files[0].filename == "notification.png"


async def test_w7_31_rapid_join_then_leave_persists_both_events_and_notifications(e2e_env, monkeypatch):
    bot, guild, db, refs = e2e_env
    raider = guild.add_member(444, "raider")
    png_bytes = _make_png_bytes()

    async def fake_fetch(url, session=None, use_cache=True):
        return png_bytes

    monkeypatch.setattr(card_assets, "fetch_image", fake_fetch)
    events_cog = EventsCog(bot)
    await events_cog.on_member_join(raider)
    guild.members.remove(raider)
    await events_cog.on_member_remove(raider)

    logs = await db.history.get_membership_logs(guild.id, limit=10)
    actions = {r["action"] for r in logs}
    assert actions == {"JOIN", "LEAVE"}
    assert len(refs["welcome"].messages) == 2


# ---------------------------------------------------------------------------
# Feature 8: Audit logging and PostgreSQL message archive (32 - 36)
# ---------------------------------------------------------------------------


async def test_w7_32_bulk_message_delete_is_audited_in_log_channel(e2e_env):
    bot, guild, db, refs = e2e_env
    alice = guild.add_member(111, "alice")
    msgs = [FakeMessage(7200 + i, refs["general"], alice, content=f"msg {i}") for i in range(5)]
    for m in msgs:
        await db.archive.insert_message(m.id, guild.id, refs["general"].id, alice.id, alice.name, False, m.content, "", m.created_at)

    log_cog = LoggingCog(bot)
    listener = getattr(log_cog, "on_raw_bulk_message_delete", None)
    assert listener is not None, "LoggingCog does not handle on_raw_bulk_message_delete at all"

    payload = SimpleNamespace(guild_id=guild.id, channel_id=refs["general"].id, message_ids={m.id for m in msgs}, cached_messages=msgs)
    await listener(payload)
    assert len(refs["logs"].messages) >= 1


async def test_w7_33_concurrent_uncached_edit_resolves_true_before_snapshot(e2e_env):
    bot, guild, db, refs = e2e_env
    alice = guild.add_member(111, "alice")
    msg_id = 7301
    await db.archive.insert_message(
        msg_id, guild.id, refs["general"].id, alice.id, alice.name, False, "original text", "", datetime.datetime.now(datetime.UTC)
    )

    archive_cog = ArchiveCog(bot)
    log_cog = LoggingCog(bot)
    payload = SimpleNamespace(
        guild_id=guild.id,
        channel_id=refs["general"].id,
        message_id=msg_id,
        cached_message=None,
        data={"content": "edited text", "author": {"id": str(alice.id), "bot": False}},
    )

    await asyncio.gather(archive_cog.on_raw_message_edit(payload), log_cog.on_raw_message_edit(payload))

    assert len(refs["logs"].messages) == 1
    card_text = "\n".join(_log_card_texts(refs["logs"].messages[0]))
    assert "original text" in card_text and "edited text" in card_text
    stored = await db.archive.get_message(msg_id)
    assert stored is not None and stored["content"] == "edited text"


async def test_w7_34_embed_unfurl_edit_without_content_does_not_overwrite_archive_or_log(e2e_env):
    bot, guild, db, refs = e2e_env
    alice = guild.add_member(111, "alice")
    msg_id = 7302
    await db.archive.insert_message(
        msg_id, guild.id, refs["general"].id, alice.id, alice.name, False, "https://example.com", "", datetime.datetime.now(datetime.UTC)
    )

    archive_cog = ArchiveCog(bot)
    log_cog = LoggingCog(bot)
    payload = SimpleNamespace(
        guild_id=guild.id,
        channel_id=refs["general"].id,
        message_id=msg_id,
        cached_message=None,
        data={"embeds": [{"title": "Example"}], "author": {"id": str(alice.id), "bot": False}},
    )
    await archive_cog.on_raw_message_edit(payload)
    await log_cog.on_raw_message_edit(payload)

    assert len(refs["logs"].messages) == 0
    stored = await db.archive.get_message(msg_id)
    assert stored is not None and stored["content"] == "https://example.com"


async def test_w7_35_role_hoist_only_toggle_does_not_emit_empty_role_update_card(e2e_env):
    bot, guild, _db, refs = e2e_env
    before_role = guild.add_role(3500, "VIP", color=0x112233)
    after_role = SimpleNamespace(
        id=before_role.id,
        name=before_role.name,
        color=before_role.color,
        hoist=True,
        mentionable=before_role.mentionable,
        mention=before_role.mention,
        guild=guild,
    )

    log_cog = LoggingCog(bot)
    await log_cog.on_guild_role_update(before_role, after_role)

    # Either no card is emitted OR any emitted card must contain non-empty change fields.
    if refs["logs"].messages:
        texts = _log_card_texts(refs["logs"].messages[0])
        assert len(texts) > 1, "LoggingCog emitted a role_update card with zero change fields on hoist toggle"


async def test_w7_36_member_timeout_only_update_emits_no_empty_member_update_card(e2e_env):
    bot, guild, _db, refs = e2e_env
    bob = guild.add_member(222, "bob")
    after_bob = SimpleNamespace(
        id=bob.id,
        name=bob.name,
        display_name=bob.display_name,
        mention=bob.mention,
        nick=bob.nick,
        roles=list(bob.roles),
        bot=False,
        display_avatar=bob.display_avatar,
        timed_out_until=datetime.datetime.now(datetime.UTC) + datetime.timedelta(minutes=10),
    )

    log_cog = LoggingCog(bot)
    await log_cog.on_member_update(bob, after_bob)
    assert len(refs["logs"].messages) == 0


# ---------------------------------------------------------------------------
# Feature 9: Reaction and button role panels (37 - 40)
# ---------------------------------------------------------------------------


async def test_w7_37_button_panel_with_unresolved_mapping_at_row_boundary_keeps_max_5_buttons_per_row(e2e_env):
    bot, guild, _db, refs = e2e_env
    roles = [guild.add_role(4200 + i, f"Role_{i}") for i in range(6)]
    # 7 mappings, row_size=5, index 5 has unresolved role_id=0!
    mappings = [
        {"role_id": roles[i].id, "label": f"R{i}", "emoji": None, "style": "secondary"}
        for i in range(5)
    ] + [
        {"role_id": 0, "role_name": "MissingRole", "label": "Missing", "emoji": None, "style": "secondary"},
        {"role_id": roles[5].id, "label": "R5", "emoji": None, "style": "secondary"},
    ]
    cfg = {"identifier": "row_cap_test", "channel_id": refs["general"].id, "mode": "buttons", "row_size": 5}
    view = build_reaction_role_panel_view(cfg, mappings, "Iris")

    action_rows = [item for item in _walk_components(view.children) if isinstance(item, discord.ui.ActionRow)]
    assert all(len(row.children) <= 5 for row in action_rows), (
        f"ActionRow exceeded Discord's 5-button limit: {[len(r.children) for r in action_rows]}"
    )


async def test_w7_38_button_panel_with_27_mappings_respects_discord_25_button_limit(e2e_env):
    bot, guild, _db, refs = e2e_env
    roles = [guild.add_role(4300 + i, f"Color_{i}") for i in range(27)]
    mappings = [{"role_id": r.id, "label": r.name, "emoji": None, "style": "secondary"} for r in roles]
    cfg = {"identifier": "max_25_test", "channel_id": refs["general"].id, "mode": "buttons", "row_size": 5}

    # Either raise ValueError cleanly during validation/build OR cap at <=5 ActionRows (<=25 buttons).
    try:
        view = build_reaction_role_panel_view(cfg, mappings, "Iris")
    except ValueError:
        return
    action_rows = [item for item in _walk_components(view.children) if isinstance(item, discord.ui.ActionRow)]
    assert len(action_rows) <= 5, f"Built {len(action_rows)} ActionRows (>5 Discord limit)"


async def test_w7_39_rapid_double_click_toggles_reaction_role_on_and_off(e2e_env):
    bot, guild, _db, refs = e2e_env
    role = guild.add_role(4401, "Updates")
    alice = guild.add_member(111, "alice")
    cog = ReactionRolesCog(bot)

    i1 = FakeInteraction(guild, alice, interaction_type=discord.InteractionType.component, data={"custom_id": f"rr_btn:{role.id}"})
    i2 = FakeInteraction(guild, alice, interaction_type=discord.InteractionType.component, data={"custom_id": f"rr_btn:{role.id}"})
    await cog.on_interaction(i1)
    await cog.on_interaction(i2)

    assert role not in alice.roles
    assert Messages.RR_ROLE_ADDED.format(role=role.name) == i1.replies[0]["content"]
    assert Messages.RR_ROLE_REMOVED.format(role=role.name) == i2.replies[0]["content"]


async def test_w7_40_cold_cache_member_reaction_removal_fetches_member_and_strips_role(e2e_env, monkeypatch):
    bot, guild, db, refs = e2e_env
    role = guild.add_role(4402, "Gamer")
    bob = guild.add_member(222, "bob", roles=[guild.default_role, role])
    panel_msg = FakeMessage(7401, refs["general"], bot.user, content="panel")
    refs["general"].messages.append(panel_msg)

    cog = ReactionRolesCog(bot)
    cog.service.reaction_message_cache[(guild.id, panel_msg.id)] = [{"emoji": "🎮", "role_id": role.id}]

    # Simulate cold member cache (get_member returns None, fetch_member succeeds).
    async def fake_fetch_member(uid):
        return bob if uid == bob.id else None

    monkeypatch.setattr(guild, "get_member", lambda uid: None)
    monkeypatch.setattr(guild, "fetch_member", fake_fetch_member)
    await cog.on_raw_reaction_remove(
        SimpleNamespace(
            guild_id=guild.id,
            channel_id=refs["general"].id,
            message_id=panel_msg.id,
            user_id=bob.id,
            member=None,
            emoji=discord.PartialEmoji(name="🎮"),
        )
    )
    assert role not in bob.roles


# ---------------------------------------------------------------------------
# Feature 10: Analytics, export, admin access, hot-reload & multi-guild (41 - 45)
# ---------------------------------------------------------------------------


async def test_w7_41_server_analysis_with_only_live_voice_does_not_poison_cache(e2e_env, monkeypatch):
    bot, guild, _db, refs = e2e_env
    alice = guild.add_member(111, "alice")
    bob = guild.add_member(222, "bob")

    t = {"now": datetime.datetime(2026, 6, 1, 12, 0, 0, tzinfo=datetime.UTC)}
    monkeypatch.setattr("iris.services.voice_tracker.utc_now", lambda: t["now"])
    monkeypatch.setattr("iris.db.repositories.voice.utc_now", lambda: t["now"])
    monkeypatch.setattr("iris.db.repositories.voice.utc_today", lambda: t["now"].date())
    monkeypatch.setattr("iris.db.repositories.analytics.utc_now", lambda: t["now"])
    monkeypatch.setattr("iris.db.repositories.analytics.utc_today", lambda: t["now"].date())

    events_cog = EventsCog(bot)
    analytics_cog = AnalyticsCog(bot)

    for m in (alice, bob):
        b, a = move_member_voice(m, refs["voice1"])
        await events_cog.on_voice_state_update(m, b, a)

    t["now"] += datetime.timedelta(minutes=40)
    inter1 = FakeInteraction(guild, alice)
    await analytics_cog.server_analysis.callback(analytics_cog, inter1, type="voice", timeframe="7")
    assert inter1.replies[0]["content"] == Messages.LB_EMPTY

    for m in (alice, bob):
        b, a = move_member_voice(m, None)
        await events_cog.on_voice_state_update(m, b, a)

    inter2 = FakeInteraction(guild, alice)
    await analytics_cog.server_analysis.callback(analytics_cog, inter2, type="voice", timeframe="7")
    assert inter2.replies[0]["file"] is not None
    assert inter2.replies[0]["file"].filename == "voice_bars.png"


async def test_w7_42_export_games_caps_top_players_at_25_and_handles_departed_players(e2e_env):
    bot, guild, db, refs = e2e_env
    for i in range(32):
        uid = 6000 + i
        guild.add_member(uid, f"player_{i}")
        await db.games.add_game_minutes(uid, guild.id, "Counter-Strike", float(10 + i))
    for i in range(3):
        ghost_id = 6100 + i
        await db.games.add_game_minutes(ghost_id, guild.id, "Counter-Strike", float(100 + i))

    export_cog = ExportCog(bot)
    payload = await export_cog.exporter.build_export(guild, section="games")
    cs_entry = next(g for g in payload["games"]["popularity_alltime"] if g["name"] == "Counter-Strike")
    assert cs_entry["players"] == 35
    assert len(cs_entry["top_players"]) == 25
    assert cs_entry["top_players"][0]["user_id"] == 6102
    assert cs_entry["top_players"][0]["display_name"] is None


async def test_w7_43_bot_owner_without_guild_admin_role_can_run_export_and_prefix_sync(e2e_env):
    bot, guild, _db, refs = e2e_env
    dave_bot_owner = guild.add_member(777, "dave_bot_owner")  # no admin role, not guild.owner_id
    bot.owner_ids.add(dave_bot_owner.id)
    non_owner_admin_role = guild.add_role(3888, "GuildAdmin", permissions=discord.Permissions(administrator=True))
    non_owner_admin = guild.add_member(778, "guild_admin", roles=[guild.default_role, non_owner_admin_role])

    export_cog = ExportCog(bot)
    admin_cog = AdminCog(bot)

    inter_dave = FakeInteraction(guild, dave_bot_owner)
    inter_dave.client = bot
    owner_check = export_cog.export_data.checks[0]
    assert await owner_check(inter_dave) is True
    await export_cog.export_data.callback(export_cog, inter_dave, section="server")
    assert len(inter_dave.replies) == 1 and inter_dave.replies[0]["file"] is not None

    sent = []

    async def fake_send(msg):
        sent.append(msg)

    ctx_dave = SimpleNamespace(bot=bot, command=admin_cog.sync_prefix, author=dave_bot_owner, guild=guild, channel=refs["admin"], send=fake_send)
    for chk in admin_cog.sync_prefix.checks:
        assert await discord.utils.maybe_coroutine(chk, ctx_dave) is True
    await admin_cog.sync_prefix.callback(admin_cog, ctx_dave, "guild")
    assert len(sent) == 1

    inter_admin = FakeInteraction(guild, non_owner_admin)
    inter_admin.client = bot
    assert await owner_check(inter_admin) is False


async def test_w7_44_hot_reloading_language_hu_to_en_updates_dynamic_ui_views(e2e_env, tmp_path, monkeypatch):
    bot, guild, db, refs = e2e_env
    alice = guild.add_member(111, "alice")
    await db.activity.record_message_activity(alice.id, guild.id, refs["general"].id, points=20.0)
    _prepare_temp_configs(tmp_path, guild.id)

    snap = Config._snapshot_domain_attrs()
    orig_dir = Config.CONFIG_DIR
    orig_lang = Config.LANGUAGE
    try:
        monkeypatch.setattr(Config, "CONFIG_DIR", str(tmp_path))
        monkeypatch.setattr(Config, "TOKEN", "test-token")
        monkeypatch.setattr(Config, "DATABASE_URL", "postgresql://test/test")

        bot_path = tmp_path / "bot.json"
        bot_data = json.loads(bot_path.read_text(encoding="utf-8"))
        bot_data["ui"]["language"] = "hu"
        bot_path.write_text(json.dumps(bot_data, ensure_ascii=False), encoding="utf-8")
        Config.reload()
        Messages.load_language(Config.LANGUAGE)
        hu_title = Messages.get_lb_title("alltime")

        bot_data["ui"]["language"] = "en"
        bot_path.write_text(json.dumps(bot_data, ensure_ascii=False), encoding="utf-8")
        Config.reload()
        Messages.load_language(Config.LANGUAGE)
        en_title = Messages.get_lb_title("alltime")

        assert hu_title != en_title
        stats_cog = StatsCog(bot)
        inter = FakeInteraction(guild, alice)
        await stats_cog.top.callback(stats_cog, inter, timeframe="alltime")
        top_text = "\n".join(getattr(c, "content", "") for c in _walk_components(inter.replies[0]["view"].children))
        assert en_title in top_text
    finally:
        Config.CONFIG_DIR = orig_dir
        for k, v in snap.items():
            setattr(Config, k, v)
        Messages.load_language(orig_lang)


async def test_w7_45_secondary_unconfigured_guild_isolated_from_primary_guild(e2e_env, monkeypatch):
    bot, guild_a, db, refs = e2e_env
    guild_b = FakeGuild(guild_id=200, name="Secondary Guild", owner_id=2)
    ch_b = guild_b.add_channel(9001, "b-chat")
    v_b = guild_b.add_channel(9002, "b-voice", channel_type=discord.ChannelType.voice)
    guild_b.me = guild_b.add_member(9999, "Iris", bot=True)
    bot.guilds.append(guild_b)

    alice_a = guild_a.add_member(111, "alice_a")
    bob_b = guild_b.add_member(111, "bob_b")
    peer_b = guild_b.add_member(222, "peer_b")

    t = {"now": datetime.datetime(2026, 6, 1, 12, 0, 0, tzinfo=datetime.UTC)}
    monkeypatch.setattr("iris.services.voice_tracker.utc_now", lambda: t["now"])
    monkeypatch.setattr("iris.db.repositories.voice.utc_now", lambda: t["now"])
    monkeypatch.setattr("iris.db.repositories.voice.utc_today", lambda: t["now"].date())
    monkeypatch.setattr("iris.db.repositories.analytics.utc_now", lambda: t["now"])
    monkeypatch.setattr("iris.db.repositories.analytics.utc_today", lambda: t["now"].date())

    events_cog = EventsCog(bot)
    await events_cog.on_message(FakeMessage(7501, refs["general"], alice_a, content="guild A only"))
    await events_cog.on_message(FakeMessage(7502, ch_b, bob_b, content="guild B message"))

    for m in (bob_b, peer_b):
        b, a = move_member_voice(m, v_b)
        await events_cog.on_voice_state_update(m, b, a)
    t["now"] += datetime.timedelta(minutes=10)
    for m in (bob_b, peer_b):
        b, a = move_member_voice(m, None)
        await events_cog.on_voice_state_update(m, b, a)

    # Scheduled inactivity check across both guilds must not crash on missing Guild A role IDs in Guild B.
    await bot.inactivity.run_inactivity_check(bot.guilds)

    row_a = await db.activity.get_user_data(111, guild_a.id)
    row_b = await db.activity.get_user_data(111, guild_b.id)
    assert row_a is not None and row_a["voice_minutes"] == 0.0
    assert row_b is not None and abs(row_b["voice_minutes"] - 10.0) < 0.01
