"""Wave 6 Adversarial E2E Workflow Scenarios (17 - 44): Stats, Elites, Panels, Notifications, Analytics, Audit & Config."""

import asyncio
import datetime
import io
import json
import shutil
from types import SimpleNamespace
from typing import Any

import aiohttp
import discord
from aiohttp import web
from discord.ext import commands
from PIL import Image

from iris.bot import IrisBot
from iris.config import Config, Messages
from iris.discord.cogs.analytics import AnalyticsCog
from iris.discord.cogs.archive import ArchiveCog
from iris.discord.cogs.elites import ElitesCog
from iris.discord.cogs.events import EventsCog
from iris.discord.cogs.export import ExportCog
from iris.discord.cogs.logging import LoggingCog
from iris.discord.cogs.reaction_roles import ReactionRolesCog
from iris.discord.cogs.stats import StatsCog
from iris.services import card_assets
from iris.services.archive_sync import HistoricalArchiveSync
from iris.services.card_assets import _normalize_avatar_url
from iris.ui.logging import _MAX_TOTAL_TEXT_CHARS
from tests.e2e.fakes import FakeInteraction, FakeMessage, _forbidden, move_member_voice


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


def _make_png_bytes(color=(30, 120, 200, 255), size=(64, 64)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGBA", size, color).save(buf, format="PNG")
    return buf.getvalue()


class _FakeEmoji:
    def __init__(self, emoji_id: int, name: str):
        self.id = emoji_id
        self.name = name

    def __str__(self) -> str:
        return f"<:{self.name}:{self.id}>"


# ---------------------------------------------------------------------------
# Feature: Leaderboards (/top), Profiles (/me), and Cache Consistency (17 - 20)
# ---------------------------------------------------------------------------


async def test_w6_17_me_selective_flush_skips_unrelated_user_buffer_and_flushes_own(e2e_env, monkeypatch):
    bot, guild, db, refs = e2e_env
    alice = guild.add_member(111, "alice")
    bob = guild.add_member(222, "bob")

    events_cog = EventsCog(bot)
    stats_cog = StatsCog(bot)
    bot.activity_tracker.buffer.enabled = True
    try:
        await db.activity.record_message_activity(bob.id, guild.id, refs["general"].id, points=1.0)
        for i in range(3):
            await events_cog.on_message(FakeMessage(2001 + i, refs["general"], alice, content=f"alice buffered {i}"))
        assert bot.activity_tracker.buffer.has_pending_for_user(alice.id, guild.id)
        assert not bot.activity_tracker.buffer.has_pending_for_user(bob.id, guild.id)

        flush_calls = {"count": 0}
        orig_flush = bot.activity_tracker.buffer.flush

        async def spy_flush():
            flush_calls["count"] += 1
            return await orig_flush()

        monkeypatch.setattr(bot.activity_tracker.buffer, "flush", spy_flush)

        inter_bob = FakeInteraction(guild, bob)
        await stats_cog.me.callback(stats_cog, inter_bob)
        assert flush_calls["count"] == 0
        assert len(inter_bob.replies) == 1

        inter_alice = FakeInteraction(guild, alice)
        await stats_cog.me.callback(stats_cog, inter_alice)
        assert flush_calls["count"] == 1
        assert not bot.activity_tracker.buffer.has_pending
        me_text = "\n".join(getattr(c, "content", "") for c in _walk_components(inter_alice.replies[0]["view"].children))
        assert "#1." in me_text
        assert inter_alice.replies[0]["file"] is not None
    finally:
        bot.activity_tracker.buffer.enabled = False


async def test_w6_18_departed_top10_member_renders_unknown_fallback_without_breaking_ranks(e2e_env):
    bot, guild, db, refs = e2e_env
    alice = guild.add_member(111, "alice")
    bob = guild.add_member(222, "bob")
    ghost_id = 999001

    await db.activity.record_message_activity(alice.id, guild.id, refs["general"].id, points=100.0)
    await db.activity.record_message_activity(ghost_id, guild.id, refs["general"].id, points=50.0)
    await db.activity.record_message_activity(bob.id, guild.id, refs["general"].id, points=20.0)

    stats_cog = StatsCog(bot)
    inter = FakeInteraction(guild, alice)
    await stats_cog.top.callback(stats_cog, inter, timeframe="alltime")

    top_text = "\n".join(getattr(c, "content", "") for c in _walk_components(inter.replies[0]["view"].children))
    unknown_label = Messages.LB_UNKNOWN_USER.format(id=ghost_id)
    assert unknown_label in top_text
    assert top_text.index(alice.mention) < top_text.index(unknown_label) < top_text.index(bob.mention)


async def test_w6_19_brand_new_member_in_live_voice_runs_me_before_ever_chatting(e2e_env, monkeypatch):
    bot, guild, _db, refs = e2e_env
    alice = guild.add_member(111, "alice")
    bob = guild.add_member(222, "bob")

    t0 = datetime.datetime(2026, 6, 1, 12, 0, 0, tzinfo=datetime.UTC)
    t = {"now": t0}
    monkeypatch.setattr("iris.services.voice_tracker.utc_now", lambda: t["now"])
    monkeypatch.setattr("iris.services.stats.utc_now", lambda: t["now"])

    events_cog = EventsCog(bot)
    b_bob, a_bob = move_member_voice(bob, refs["voice1"])
    await events_cog.on_voice_state_update(bob, b_bob, a_bob)
    b_alice, a_alice = move_member_voice(alice, refs["voice1"])
    await events_cog.on_voice_state_update(alice, b_alice, a_alice)

    t["now"] = t0 + datetime.timedelta(minutes=5)
    stats_cog = StatsCog(bot)
    inter = FakeInteraction(guild, alice)
    await stats_cog.me.callback(stats_cog, inter)

    assert len(inter.replies) == 1
    assert inter.replies[0]["view"] is not None
    assert inter.replies[0]["file"] is not None
    img = Image.open(inter.replies[0]["file"].fp)
    assert img.format == "PNG"


async def test_w6_20_cached_top_timeframe_invalidates_immediately_after_flushed_activity(e2e_env):
    bot, guild, db, refs = e2e_env
    alice = guild.add_member(111, "alice")
    bob = guild.add_member(222, "bob")
    await db.activity.record_message_activity(alice.id, guild.id, refs["general"].id, points=20.0)

    stats_cog = StatsCog(bot)
    inter1 = FakeInteraction(guild, alice)
    await stats_cog.top.callback(stats_cog, inter1, timeframe="alltime")

    inter_w = FakeInteraction(
        guild, alice, interaction_type=discord.InteractionType.component, data={"custom_id": "top:alltime:weekly"}
    )
    await stats_cog.on_interaction(inter_w)

    for _i in range(5):
        await db.activity.record_message_activity(bob.id, guild.id, refs["general"].id, points=10.0)

    inter_back = FakeInteraction(
        guild, alice, interaction_type=discord.InteractionType.component, data={"custom_id": "top:weekly:alltime"}
    )
    await stats_cog.on_interaction(inter_back)
    text_back = "\n".join(getattr(c, "content", "") for c in _walk_components(inter_back.edits[0]["view"].children))
    assert text_back.index(bob.mention) < text_back.index(alice.mention)


# ---------------------------------------------------------------------------
# Feature: Weekly Elites & Role Provisioning (21 - 25)
# ---------------------------------------------------------------------------


def _seed_elite_roles(guild, monkeypatch):
    roles = {
        "spotify": guild.add_role(6001, "SpotiViber", position=2),
        "godgamer": guild.add_role(6002, "GodGamer", position=2),
        "variety": guild.add_role(6003, "VarietyGamer", position=2),
        "streamer": guild.add_role(6004, "Streamer", position=2),
        "media": guild.add_role(6005, "MemeLord", position=2),
        "hall_of_fame": guild.add_role(6006, "GOAT", position=2),
    }
    monkeypatch.setattr(
        Config,
        "ELITE_ROLES",
        {
            k: {"role_id": r.id, "name": r.name, "color": "0x1DB954"}
            for k, r in roles.items()
        },
    )
    return roles


async def test_w6_21_three_category_monday_win_grants_goat_role_exactly_once(e2e_env, monkeypatch):
    bot, guild, db, _refs = e2e_env
    alice = guild.add_member(111, "alice")
    roles = _seed_elite_roles(guild, monkeypatch)

    await db.elites.log_elite_wins_batch([
        (alice.id, guild.id, "spotify", datetime.date(2026, 11, 16)),
        (alice.id, guild.id, "spotify", datetime.date(2026, 11, 23)),
        (alice.id, guild.id, "spotify", datetime.date(2026, 11, 30)),
    ])

    last_week = datetime.date(2026, 12, 10)
    async with db.pool.acquire() as conn:
        await conn.execute(
            "INSERT INTO daily_stats (user_id, guild_id, channel_id, date, spotify_minutes, stream_minutes, media_count) "
            "VALUES ($1, $2, 0, $3, 200, 150, 10)",
            alice.id,
            guild.id,
            last_week,
        )

    add_calls = []
    orig_add_roles = alice.add_roles

    async def spy_add_roles(*r_args):
        add_calls.extend(r.name for r in r_args)
        return await orig_add_roles(*r_args)

    monkeypatch.setattr(alice, "add_roles", spy_add_roles)
    monday = datetime.datetime(2026, 12, 14, 0, 15, tzinfo=datetime.UTC)
    cog = ElitesCog(bot)
    await cog.service.run_weekly_elites(guild, now=monday)

    assert add_calls.count("GOAT") == 1
    assert roles["spotify"] in alice.roles
    assert roles["streamer"] in alice.roles
    assert roles["media"] in alice.roles
    assert roles["hall_of_fame"] in alice.roles
    wins = await db.elites.get_elite_wins(alice.id, guild.id)
    assert sum(wins.values()) == 6


async def test_w6_22_transient_http_error_on_monday_elite_grant_allows_clean_retry(e2e_env, monkeypatch):
    bot, guild, db, _refs = e2e_env
    alice = guild.add_member(111, "alice")
    roles = _seed_elite_roles(guild, monkeypatch)

    last_week = datetime.date(2026, 12, 10)
    async with db.pool.acquire() as conn:
        await conn.execute(
            "INSERT INTO daily_stats (user_id, guild_id, channel_id, date, spotify_minutes) VALUES ($1, $2, 0, $3, 120)",
            alice.id,
            guild.id,
            last_week,
        )

    orig_add_roles = alice.add_roles
    should_fail = {"flag": True}

    async def flaky_add_roles(*r_args):
        if should_fail["flag"]:
            raise discord.HTTPException(SimpleNamespace(status=500, reason="Internal Error"), "boom")
        return await orig_add_roles(*r_args)

    monkeypatch.setattr(alice, "add_roles", flaky_add_roles)
    monday = datetime.datetime(2026, 12, 14, 0, 15, tzinfo=datetime.UTC)
    monkeypatch.setattr("iris.discord.cogs.elites.utc_now", lambda: monday)

    cog = ElitesCog(bot)
    # Tasks loop catches TRANSIENT_TASK_ERRORS on first attempt and must NOT record win_date.
    await cog.weekly_elites_task.coro(cog)
    assert await db.elites.get_last_elites_run_date(guild.id) is None

    should_fail["flag"] = False
    await cog.weekly_elites_task.coro(cog)
    assert roles["spotify"] in alice.roles
    assert await db.elites.get_last_elites_run_date(guild.id) == monday.date()


async def test_w6_23_hot_reloading_renamed_elite_role_updates_existing_role_in_place(e2e_env, tmp_path, monkeypatch):
    bot, guild, db, _refs = e2e_env
    alice = guild.add_member(111, "alice")
    roles = _seed_elite_roles(guild, monkeypatch)
    alice.roles.append(roles["spotify"])

    await db.elites.upsert_elite_role_states_batch(guild.id, {"spotify": roles["spotify"].id})

    src_cfg_dir = Config.CONFIG_DIR
    shutil.copytree(src_cfg_dir, tmp_path, dirs_exist_ok=True)
    elites_path = tmp_path / "elites.json"
    elites_data = json.loads(elites_path.read_text(encoding="utf-8"))
    elites_data["spotify"]["role_id"] = 0
    elites_data["spotify"]["name"] = "SpotiKing"
    for k in ("godgamer", "variety", "streamer", "media", "hall_of_fame"):
        if k in elites_data and isinstance(elites_data[k], dict):
            elites_data[k]["role_id"] = roles[k].id
            elites_data[k]["name"] = roles[k].name
    elites_path.write_text(json.dumps(elites_data, ensure_ascii=False), encoding="utf-8")

    snap = Config._snapshot_domain_attrs()
    orig_dir = Config.CONFIG_DIR
    try:
        monkeypatch.setattr(Config, "CONFIG_DIR", str(tmp_path))
        monkeypatch.setattr(Config, "TOKEN", "test-token")
        monkeypatch.setattr(Config, "DATABASE_URL", "postgresql://test/test")
        # Update guild_id/roles in bot.json copy so validation passes cleanly.
        bot_path = tmp_path / "bot.json"
        bot_data = json.loads(bot_path.read_text(encoding="utf-8"))
        bot_data["channels"]["guild_id"] = guild.id
        bot_data["roles"]["stage_1_id"] = _refs_id = 3001
        bot_data["roles"]["stage_2_id"] = 3002
        bot_data["roles"]["basic_member_role_id"] = 3003
        bot_path.write_text(json.dumps(bot_data, ensure_ascii=False), encoding="utf-8")

        assert Config.reload() is True
        cog = ElitesCog(bot)
        await cog.on_ready()

        assert roles["spotify"].name == "SpotiKing"
        assert roles["spotify"] in alice.roles
        assert sum(1 for r in guild.roles if r.name == "SpotiKing") == 1
    finally:
        Config.CONFIG_DIR = orig_dir
        for k, v in snap.items():
            setattr(Config, k, v)


async def test_w6_24_departed_previous_winner_skipped_without_blocking_new_winner(e2e_env, monkeypatch):
    bot, guild, db, _refs = e2e_env
    bob = guild.add_member(222, "bob")
    roles = _seed_elite_roles(guild, monkeypatch)

    await db.elites.log_elite_wins_batch([(999888, guild.id, "streamer", datetime.date(2026, 12, 7))])
    last_week = datetime.date(2026, 12, 10)
    async with db.pool.acquire() as conn:
        await conn.execute(
            "INSERT INTO daily_stats (user_id, guild_id, channel_id, date, stream_minutes) VALUES ($1, $2, 0, $3, 90)",
            bob.id,
            guild.id,
            last_week,
        )

    monday = datetime.datetime(2026, 12, 14, 0, 15, tzinfo=datetime.UTC)
    cog = ElitesCog(bot)
    await cog.service.run_weekly_elites(guild, now=monday)

    assert roles["streamer"] in bob.roles
    assert (await db.elites.get_last_elites(guild.id))["streamer"] == bob.id


async def test_w6_25_assigning_exclude_role_midweek_immediately_promotes_second_place_on_elites(e2e_env, monkeypatch):
    bot, guild, db, refs = e2e_env
    alice = guild.add_member(111, "alice")
    bob = guild.add_member(222, "bob", display_name="BobSecond")
    charlie = guild.add_member(333, "charlie")
    _seed_elite_roles(guild, monkeypatch)

    now = datetime.datetime(2026, 12, 16, 12, 0, tzinfo=datetime.UTC)
    monkeypatch.setattr("iris.discord.cogs.elites.utc_now", lambda: now)
    today = now.date()
    async with db.pool.acquire() as conn:
        await conn.execute(
            "INSERT INTO daily_stats (user_id, guild_id, channel_id, date, spotify_minutes) VALUES ($1, $2, 0, $3, 300)",
            alice.id,
            guild.id,
            today,
        )
        await conn.execute(
            "INSERT INTO daily_stats (user_id, guild_id, channel_id, date, spotify_minutes) VALUES ($1, $2, 0, $3, 150)",
            bob.id,
            guild.id,
            today,
        )
        await conn.execute(
            "INSERT INTO daily_stats (user_id, guild_id, channel_id, date, spotify_minutes) VALUES ($1, $2, 0, $3, 50)",
            charlie.id,
            guild.id,
            today,
        )

    alice.roles.append(refs["r_s1"])  # Config.ELITE_EXCLUDE_ROLE_ID == r_s1.id
    cog = ElitesCog(bot)
    inter = FakeInteraction(guild, charlie)
    await cog.elites.callback(cog, inter)

    view = inter.replies[0]["view"]
    text = "\n".join(getattr(c, "content", "") for c in _walk_components(view.children))
    assert "BobSecond" in text
    assert "50p / 150p" in text


# ---------------------------------------------------------------------------
# Feature: Reaction and Button Role Panels (26 - 29)
# ---------------------------------------------------------------------------


async def test_w6_26_adding_button_to_multi_row_panel_edits_in_place_and_works(e2e_env, monkeypatch):
    bot, guild, db, refs = e2e_env
    alice = guild.add_member(111, "alice")
    roles = [guild.add_role(7100 + i, f"Role{i}", position=2) for i in range(7)]

    base_mappings = [{"role_id": r.id, "label": r.name} for r in roles[:6]]
    panel = {
        "identifier": "roles_panel",
        "enabled": True,
        "channel_id": refs["general"].id,
        "mode": "buttons",
        "title": "Roles",
        "description": "Pick",
        "row_size": 5,
        "mappings": base_mappings,
    }
    monkeypatch.setattr(Config, "REACTION_ROLES", [panel])

    cog = ReactionRolesCog(bot)
    await cog.service.init_panels()
    msg = refs["general"].messages[0]
    first_msg_id = msg.id

    panel["mappings"] = [{"role_id": r.id, "label": r.name} for r in roles]
    await cog.service.init_panels()

    assert len(refs["general"].messages) == 1
    assert refs["general"].messages[0].id == first_msg_id
    assert len(msg.edited_history) == 1

    inter = FakeInteraction(
        guild, alice, interaction_type=discord.InteractionType.component, data={"custom_id": f"rr_btn:{roles[6].id}"}
    )
    await cog.on_interaction(inter)
    assert roles[6] in alice.roles


async def test_w6_27_panel_channel_migration_succeeds_when_old_delete_is_forbidden(e2e_env, monkeypatch, caplog):
    bot, guild, db, refs = e2e_env
    alice = guild.add_member(111, "alice")
    role = guild.add_role(7200, "Gamer", position=2)
    old_msg = FakeMessage(72001, refs["general"], bot.user, content="old panel")
    refs["general"].messages.append(old_msg)

    async def fail_delete():
        raise _forbidden("Missing manage_messages")

    monkeypatch.setattr(old_msg, "delete", fail_delete)
    await db.reaction_roles.save_reaction_role_message(guild.id, "migrate_panel", refs["general"].id, old_msg.id)

    monkeypatch.setattr(
        Config,
        "REACTION_ROLES",
        [
            {
                "identifier": "migrate_panel",
                "enabled": True,
                "channel_id": refs["admin"].id,
                "mode": "buttons",
                "title": "Moved",
                "description": "Here",
                "mappings": [{"role_id": role.id, "label": "Gamer"}],
            }
        ],
    )

    cog = ReactionRolesCog(bot)
    with caplog.at_level("WARNING", logger="ActivityBot"):
        await cog.service.init_panels()

    assert len(refs["admin"].messages) == 1
    saved = await db.reaction_roles.get_reaction_role_message(guild.id, "migrate_panel")
    assert saved == (refs["admin"].id, refs["admin"].messages[0].id)
    assert any("Could not delete previous reaction role message" in r.message for r in caplog.records)

    inter = FakeInteraction(
        guild, alice, interaction_type=discord.InteractionType.component, data={"custom_id": f"rr_btn:{role.id}"}
    )
    await cog.on_interaction(inter)
    assert role in alice.roles


async def test_w6_28_adding_mapping_to_reaction_panel_adds_only_missing_reaction(e2e_env, monkeypatch):
    bot, guild, _db, refs = e2e_env
    alice = guild.add_member(111, "alice")
    r1 = guild.add_role(7301, "One", position=2)
    r2 = guild.add_role(7302, "Two", position=2)
    r3 = guild.add_role(7303, "Three", position=2)

    panel = {
        "identifier": "rx_panel",
        "enabled": True,
        "channel_id": refs["general"].id,
        "mode": "reactions",
        "title": "React",
        "description": "Pick",
        "mappings": [
            {"role_id": r1.id, "label": "One", "emoji": "🔥"},
            {"role_id": r2.id, "label": "Two", "emoji": "⭐"},
        ],
    }
    monkeypatch.setattr(Config, "REACTION_ROLES", [panel])

    cog = ReactionRolesCog(bot)
    await cog.service.init_panels()
    msg = refs["general"].messages[0]
    assert msg.reactions_added == ["🔥", "⭐"]
    msg.reactions_added.clear()

    panel["mappings"].append({"role_id": r3.id, "label": "Three", "emoji": "🚀"})
    await cog.service.init_panels()
    assert msg.reactions_added == ["🚀"]

    await cog.on_raw_reaction_add(
        SimpleNamespace(
            guild_id=guild.id,
            channel_id=refs["general"].id,
            message_id=msg.id,
            user_id=alice.id,
            member=alice,
            emoji=discord.PartialEmoji(name="🚀"),
        )
    )
    assert r3 in alice.roles


async def test_w6_29_unresolved_zero_role_mapping_skipped_without_breaking_sibling_buttons(e2e_env, monkeypatch):
    bot, guild, _db, refs = e2e_env
    alice = guild.add_member(111, "alice")
    r_valid1 = guild.add_role(7401, "ValidOne", position=2)
    r_valid2 = guild.add_role(7402, "ValidTwo", position=2)

    monkeypatch.setattr(
        Config,
        "REACTION_ROLES",
        [
            {
                "identifier": "partial_btn_panel",
                "enabled": True,
                "channel_id": refs["general"].id,
                "mode": "buttons",
                "title": "Buttons",
                "description": "Pick",
                "row_size": 5,
                "mappings": [
                    {"role_id": 0, "role_name": "DoesNotExist", "label": "Ghost"},
                    {"role_id": r_valid1.id, "label": "ValidOne"},
                    {"role_id": r_valid2.id, "label": "ValidTwo"},
                ],
            }
        ],
    )

    cog = ReactionRolesCog(bot)
    await cog.service.init_panels()
    msg = refs["general"].messages[0]
    buttons = [c for c in _walk_components(msg.view.children) if isinstance(c, discord.ui.Button)]
    assert [b.custom_id for b in buttons] == [f"rr_btn:{r_valid1.id}", f"rr_btn:{r_valid2.id}"]

    inter = FakeInteraction(
        guild, alice, interaction_type=discord.InteractionType.component, data={"custom_id": f"rr_btn:{r_valid1.id}"}
    )
    await cog.on_interaction(inter)
    assert r_valid1 in alice.roles


# ---------------------------------------------------------------------------
# Feature: Welcome, Leave, and Boost Notifications (30 - 32)
# ---------------------------------------------------------------------------


async def test_w6_30_embed_notification_handles_missing_guild_icon_and_skips_empty_fields(e2e_env, monkeypatch, caplog):
    bot, guild, _db, refs = e2e_env
    guild.icon = None
    alice = guild.add_member(111, "alice")
    monkeypatch.setattr(
        Config,
        "LEAVE",
        {
            "enabled": True,
            "mode": "embed",
            "channel_id": refs["welcome"].id,
            "title": "Bye",
            "description": "{user.name} left",
            "footer_text": "Guild count {member_count}",
            "footer_icon": "{guild.icon}",
            "fields": [
                {"name": "", "value": "ignored"},
                {"name": "Members", "value": "{member_count}", "inline": True},
            ],
        },
    )

    cog = EventsCog(bot)
    with caplog.at_level("WARNING", logger="ActivityBot"):
        await cog.on_member_remove(alice)

    assert len(refs["welcome"].messages) == 1
    emb = refs["welcome"].messages[0].embeds[0]
    assert len(emb.fields) == 1
    assert emb.fields[0].name == "Members"
    assert emb.footer.icon_url is None
    assert any("empty name/value" in r.message for r in caplog.records)


async def test_w6_31_welcome_card_normalizes_cdn_avatar_and_caches_remote_background(e2e_env, monkeypatch):
    bot, guild, _db, refs = e2e_env
    assert _normalize_avatar_url("https://cdn.discordapp.com/avatars/111/hash.png") == (
        "https://cdn.discordapp.com/avatars/111/hash.png?size=256"
    )
    assert _normalize_avatar_url("https://cdn.discordapp.com/avatars/111/hash.png?size=128") == (
        "https://cdn.discordapp.com/avatars/111/hash.png?size=128"
    )

    bg_png = _make_png_bytes((20, 40, 80, 255), size=(400, 200))
    av_png = _make_png_bytes((220, 120, 30, 255), size=(128, 128))
    hits = {"bg": 0, "av": 0}

    async def handle_bg(_req):
        hits["bg"] += 1
        return web.Response(body=bg_png, content_type="image/png")

    async def handle_av(_req):
        hits["av"] += 1
        return web.Response(body=av_png, content_type="image/png")

    app = web.Application()
    app.router.add_get("/bg.png", handle_bg)
    app.router.add_get("/av.png", handle_av)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    server: Any = site._server
    assert server is not None
    port = server.sockets[0].getsockname()[1]

    card_assets._REMOTE_IMAGE_CACHE.clear()
    session = aiohttp.ClientSession()
    bot.http_session = session
    try:
        monkeypatch.setattr(
            Config,
            "WELCOME",
            {
                **Config.WELCOME,
                "mode": "image",
                "images": [f"http://127.0.0.1:{port}/bg.png"],
            },
        )
        alice = guild.add_member(111, "alice")
        bob = guild.add_member(222, "bob")
        alice.display_avatar.url = f"http://127.0.0.1:{port}/av.png?who=1"
        bob.display_avatar.url = f"http://127.0.0.1:{port}/av.png?who=2"

        cog = EventsCog(bot)
        await cog.on_member_join(alice)
        await cog.on_member_join(bob)

        assert hits["bg"] == 1
        assert hits["av"] == 2
        assert len(refs["welcome"].messages) == 2
        for msg in refs["welcome"].messages:
            img = Image.open(msg.files[0].fp)
            assert img.format == "PNG"
    finally:
        await session.close()
        await runner.cleanup()


async def test_w6_32_deleted_welcome_channel_still_persists_membership_and_activity(e2e_env, monkeypatch, caplog):
    bot, guild, db, refs = e2e_env
    alice = guild.add_member(111, "alice")
    monkeypatch.setattr(Config, "WELCOME", {**Config.WELCOME, "enabled": True, "channel_id": 9999999})

    cog = EventsCog(bot)
    with caplog.at_level("WARNING", logger="ActivityBot"):
        await cog.on_member_join(alice)

    u_row = await db.activity.get_user_data(alice.id, guild.id)
    assert u_row is not None and u_row["joined_at"] is not None
    m_logs = await db.history.get_membership_logs(guild.id, limit=5)
    assert any(r[0] == alice.id and r[1] == "JOIN" for r in m_logs)
    assert any("not found" in r.message for r in caplog.records)


# ---------------------------------------------------------------------------
# Feature: Server Analytics (/server-analysis) and Exports (/export) (33 - 36)
# ---------------------------------------------------------------------------


async def test_w6_33_archive_epoch_invalidates_peak_cache_without_evicting_voice_cache(e2e_env, monkeypatch):
    bot, guild, db, refs = e2e_env
    alice = guild.add_member(111, "alice")
    now = datetime.datetime.now(datetime.UTC)
    await db.archive.insert_message(33001, guild.id, refs["general"].id, alice.id, alice.name, False, "hi", "", now)
    await db.voice.start_voice_session(alice.id, guild.id, refs["voice1"].id, now - datetime.timedelta(minutes=20), 2.0, False, None)
    await db.voice.finalize_voice_session_tx(alice.id, guild.id, refs["voice1"].id, now, 2.0, False, None, True)

    peak_calls = {"count": 0}
    voice_calls = {"count": 0}
    orig_peak = db.analytics.get_peak_activity_raw
    orig_voice = db.analytics.get_voice_usage_raw

    async def spy_peak(*a, **kw):
        peak_calls["count"] += 1
        return await orig_peak(*a, **kw)

    async def spy_voice(*a, **kw):
        voice_calls["count"] += 1
        return await orig_voice(*a, **kw)

    monkeypatch.setattr(db.analytics, "get_peak_activity_raw", spy_peak)
    monkeypatch.setattr(db.analytics, "get_voice_usage_raw", spy_voice)

    cog = AnalyticsCog(bot)
    await cog.service.get_analysis_chart(guild, "peak", "30")
    await cog.service.get_analysis_chart(guild, "voice", "30")
    assert peak_calls["count"] == 1 and voice_calls["count"] == 1

    # Archiving another message bumps "archive" epoch only, NOT "voice" epoch.
    await db.archive.insert_message(33002, guild.id, refs["general"].id, alice.id, alice.name, False, "hi2", "", now)
    await cog.service.get_analysis_chart(guild, "peak", "30")
    await cog.service.get_analysis_chart(guild, "voice", "30")
    assert peak_calls["count"] == 2
    assert voice_calls["count"] == 1


async def test_w6_34_server_analysis_text_channels_renders_deleted_channel_with_hash_id(e2e_env):
    bot, guild, db, refs = e2e_env
    alice = guild.add_member(111, "alice")
    deleted_ch_id = 888777
    await db.activity.record_message_activity(alice.id, guild.id, deleted_ch_id, points=5.0)
    await db.activity.add_spotify_minutes(alice.id, guild.id, 30.0)  # channel_id=0 row must be excluded

    raw = await db.analytics.get_channel_activity_raw(guild.id, days=None)
    assert [row[0] for row in raw] == [deleted_ch_id]

    cog = AnalyticsCog(bot)
    inter = FakeInteraction(guild, alice)
    await cog.server_analysis.callback(cog, inter, type="text_channels", timeframe="alltime")

    assert len(inter.replies) == 1
    assert inter.replies[0]["file"] is not None
    img = Image.open(inter.replies[0]["file"].fp)
    assert img.format == "PNG"

    # New message activity invalidates the text_channels cache via "activity" epoch.
    await db.activity.record_message_activity(alice.id, guild.id, refs["general"].id, points=5.0)
    inter2 = FakeInteraction(guild, alice)
    await cog.server_analysis.callback(cog, inter2, type="text_channels", timeframe="30")
    assert inter2.replies[0]["file"] is not None


async def test_w6_35_export_logs_respects_days_window_and_formats_deleted_entities(e2e_env):
    bot, guild, db, refs = e2e_env
    alice = guild.add_member(111, "alice")
    now = datetime.datetime.now(datetime.UTC)
    recent = now - datetime.timedelta(days=3)
    old = now - datetime.timedelta(days=20)

    async with db.pool.acquire() as conn:
        await conn.execute(
            "INSERT INTO voice_sessions (user_id, guild_id, channel_id, start_time, end_time, duration_minutes, stream_detail, is_streaming) "
            "VALUES ($1, $2, $3, $4, $5, $6, $7, TRUE)",
            alice.id,
            guild.id,
            999444,
            recent.replace(tzinfo=None),
            (recent + datetime.timedelta(minutes=15)).replace(tzinfo=None),
            15.0,
            "GameStream",
        )
        await conn.execute(
            "INSERT INTO voice_sessions (user_id, guild_id, channel_id, start_time, end_time, duration_minutes, stream_detail, is_streaming) "
            "VALUES ($1, $2, $3, $4, $5, $6, $7, TRUE)",
            alice.id,
            guild.id,
            refs["voice1"].id,
            old.replace(tzinfo=None),
            (old + datetime.timedelta(minutes=40)).replace(tzinfo=None),
            40.0,
            "OldStream",
        )
    await db.history.log_membership_event(888999, guild.id, "LEAVE")

    cog = ExportCog(bot)
    owner = guild.add_member(1, "owner")
    inter = FakeInteraction(guild, owner)
    await cog.export_data.callback(cog, inter, section="logs", days=7)

    payload = json.loads(inter.replies[0]["file"].fp.read().decode("utf-8"))
    assert len(payload["logs"]["streams"]) == 1
    assert payload["logs"]["streams"][0]["channel_name"] is None
    assert payload["logs"]["membership"][0]["display_name"] is None
    assert payload["meta"]["summary"]["streams"] == 1
    assert payload["meta"]["summary"]["membership_logs"] == 1


async def test_w6_36_export_all_on_empty_guild_produces_valid_schema_v1_with_zeroes(e2e_env):
    bot, guild, _db, _refs = e2e_env
    owner = guild.add_member(1, "owner")
    cog = ExportCog(bot)
    inter = FakeInteraction(guild, owner)
    await cog.export_data.callback(cog, inter, section="all", days=30)

    payload = json.loads(inter.replies[0]["file"].fp.read().decode("utf-8"))
    assert payload["meta"]["schema_version"] == 1
    assert payload["members"] == []
    assert payload["games"]["popularity_alltime"] == []
    assert payload["logs"]["streams"] == []
    assert payload["meta"]["summary"]["members_tracked"] == 0


# ---------------------------------------------------------------------------
# Feature: Audit Logging, Archive Sync, and Shutdown (37 - 40)
# ---------------------------------------------------------------------------


async def test_w6_37_huge_uncached_message_edit_stays_within_v2_character_budget(e2e_env):
    bot, guild, db, refs = e2e_env
    alice = guild.add_member(111, "alice")
    before_text = "A" * 3800
    after_text = "B" * 3800
    await db.archive.insert_message(
        37001, guild.id, refs["general"].id, alice.id, alice.name, False, before_text, "", datetime.datetime.now(datetime.UTC)
    )

    archive_cog = ArchiveCog(bot)
    log_cog = LoggingCog(bot)
    payload = SimpleNamespace(
        guild_id=guild.id,
        channel_id=refs["general"].id,
        message_id=37001,
        cached_message=None,
        data={"content": after_text, "author": {"id": str(alice.id), "bot": False}},
    )
    await archive_cog.on_raw_message_edit(payload)
    await log_cog.on_raw_message_edit(payload)

    assert len(refs["logs"].messages) == 1
    texts = _log_card_texts(refs["logs"].messages[0])
    assert sum(len(t) for t in texts) <= _MAX_TOTAL_TEXT_CHARS + 50
    assert any("..." in t for t in texts)


async def test_w6_38_deleted_event_specific_log_channel_warns_once_without_global_fallback(e2e_env, monkeypatch, caplog):
    bot, guild, _db, refs = e2e_env
    alice = guild.add_member(111, "alice")
    events_cfg = {**Config.LOGGING["events"], "voice_join": {"enabled": True, "channel_id": 999888777}}
    monkeypatch.setattr(Config, "LOGGING", {**Config.LOGGING, "events": events_cfg})

    log_cog = LoggingCog(bot)
    b1, a1 = move_member_voice(alice, refs["voice1"])
    with caplog.at_level("WARNING", logger="ActivityBot"):
        await log_cog.on_voice_state_update(alice, b1, a1)
        b_tmp, a_tmp = move_member_voice(alice, None)
        b2, a2 = move_member_voice(alice, refs["voice1"])
        await log_cog.on_voice_state_update(alice, b2, a2)

    warn_msgs = [r for r in caplog.records if "999888777" in r.message]
    assert len(warn_msgs) == 1
    assert len(refs["logs"].messages) == 0

    await log_cog.on_voice_state_update(alice, b_tmp, a_tmp)
    assert len(refs["logs"].messages) == 1


async def test_w6_39_mixed_emoji_update_skips_audit_lookup_for_disabled_delete_event(e2e_env, monkeypatch):
    bot, guild, _db, refs = e2e_env
    mod = guild.add_member(2, "mod")
    e_keep = _FakeEmoji(801, "old_name")
    e_del = _FakeEmoji(802, "removed")
    e_renamed = _FakeEmoji(801, "new_name")
    e_new = _FakeEmoji(803, "added")

    now = datetime.datetime.now(datetime.UTC)
    guild.audit_entries.extend([
        SimpleNamespace(action=discord.AuditLogAction.emoji_create, target=e_new, user=mod, created_at=now),
        SimpleNamespace(action=discord.AuditLogAction.emoji_update, target=e_renamed, user=mod, created_at=now),
        SimpleNamespace(action=discord.AuditLogAction.emoji_delete, target=e_del, user=mod, created_at=now),
    ])

    events_cfg = {**Config.LOGGING["events"], "emoji_delete": {"enabled": False, "channel_id": None}}
    monkeypatch.setattr(Config, "LOGGING", {**Config.LOGGING, "events": events_cfg})

    queried_actions = []
    orig_audit_logs = guild.audit_logs

    def spy_audit_logs(*, action=None, limit=5):
        queried_actions.append(action)
        return orig_audit_logs(action=action, limit=limit)

    monkeypatch.setattr(guild, "audit_logs", spy_audit_logs)
    log_cog = LoggingCog(bot)
    await log_cog.on_guild_emojis_update(guild, [e_keep, e_del], [e_renamed, e_new])

    assert discord.AuditLogAction.emoji_delete not in queried_actions
    assert len(refs["logs"].messages) == 2


async def test_w6_40_shutdown_flush_and_partial_historical_cursor_avoid_duplicate_sync_on_reboot(e2e_env, monkeypatch):
    bot, guild, db, refs = e2e_env
    alice = guild.add_member(111, "alice")

    # Populate 12 historical messages (IDs 4990..5001).
    for mid in range(4990, 5002):
        refs["general"].messages.append(FakeMessage(mid, refs["general"], alice, content=f"hist {mid}"))
    for ch in guild.text_channels:
        if ch.id != refs["general"].id:
            await db.archive.update_sync_state(guild.id, ch.id, None, True)

    monkeypatch.setattr(
        Config,
        "LOGGING",
        {
            **Config.LOGGING,
            "archive": {"enabled": True, "retention_days": 30, "historical_sync": {"enabled": True, "delay_seconds": 5, "batch_size": 5}},
        },
    )

    archive_cog = ArchiveCog(bot)
    bot.archive.buffering_enabled = True
    try:
        # First backfill tick fetches 5 newest: 5001..4997 -> cursor oldest_message_id=4997.
        await archive_cog.historical_sync.run_tick()
        state = (await db.archive.get_sync_states_for_guild(guild.id))[refs["general"].id]
        assert state["oldest_message_id"] == 4997

        # Buffer 3 live messages before shutdown.
        for live_id in (6001, 6002, 6003):
            await archive_cog.on_message(FakeMessage(live_id, refs["general"], alice, content=f"live {live_id}"))
        assert len(bot.archive.pending_messages) == 3

        real_bot = IrisBot.__new__(IrisBot)
        real_bot.db = db
        real_bot.activity_tracker = bot.activity_tracker
        real_bot.archive = bot.archive
        real_bot.http_session = None
        monkeypatch.setattr(commands.Bot, "close", lambda _self: asyncio.sleep(0))
        orig_close = db.close
        monkeypatch.setattr(db, "close", lambda: asyncio.sleep(0))
        await real_bot.close()
        monkeypatch.setattr(db, "close", orig_close)

        for live_id in (6001, 6002, 6003):
            assert await db.archive.get_message(live_id) is not None
    finally:
        bot.archive.buffering_enabled = False

    # Reboot: fresh HistoricalArchiveSync resumes from DB cursor (< 4997) without re-fetching 4997..5001.
    fetched_ids = []
    orig_history = refs["general"].history

    async def spy_history(*, limit=100, before=None):
        async for m in orig_history(limit=limit, before=before):
            fetched_ids.append(m.id)
            yield m

    monkeypatch.setattr(refs["general"], "history", spy_history)
    sync2 = HistoricalArchiveSync(bot)
    await sync2.run_tick()
    assert fetched_ids == [4996, 4995, 4994, 4993, 4992]


# ---------------------------------------------------------------------------
# Feature: Configuration Hot-Reload, Access Control, and Command Guards (41 - 44)
# ---------------------------------------------------------------------------


def _prepare_temp_configs(tmp_path, guild_id: int) -> None:
    shutil.copytree(Config.CONFIG_DIR, tmp_path, dirs_exist_ok=True)
    bot_path = tmp_path / "bot.json"
    bot_data = json.loads(bot_path.read_text(encoding="utf-8"))
    bot_data["channels"]["guild_id"] = guild_id
    bot_data["roles"]["stage_1_id"] = 3001
    bot_data["roles"]["stage_2_id"] = 3002
    bot_data["roles"]["basic_member_role_id"] = 3003
    bot_path.write_text(json.dumps(bot_data, ensure_ascii=False), encoding="utf-8")


async def test_w6_41_failed_config_reload_rolls_back_atomically_preserving_live_tracking(e2e_env, tmp_path, monkeypatch):
    bot, guild, db, refs = e2e_env
    alice = guild.add_member(111, "alice")
    _prepare_temp_configs(tmp_path, guild.id)

    bot_path = tmp_path / "bot.json"
    bad_data = json.loads(bot_path.read_text(encoding="utf-8"))
    bad_data["user_mapping"] = {"111": 222, "222": 111}
    bot_path.write_text(json.dumps(bad_data, ensure_ascii=False), encoding="utf-8")

    snap = Config._snapshot_domain_attrs()
    orig_dir = Config.CONFIG_DIR
    try:
        monkeypatch.setattr(Config, "CONFIG_DIR", str(tmp_path))
        monkeypatch.setattr(Config, "TOKEN", "test-token")
        monkeypatch.setattr(Config, "DATABASE_URL", "postgresql://test/test")
        prev_prefix = Config.PREFIX

        try:
            Config.reload()
            raise AssertionError("Expected Config.reload() to fail on cyclic user_mapping")
        except ValueError:
            pass

        assert prev_prefix == Config.PREFIX
        assert Config.USER_MAPPING == {}

        events_cog = EventsCog(bot)
        await events_cog.on_message(FakeMessage(41001, refs["general"], alice, content="still works"))
        row = await db.activity.get_user_data(alice.id, guild.id)
        assert row is not None and row["message_count"] == 1
    finally:
        Config.CONFIG_DIR = orig_dir
        for k, v in snap.items():
            setattr(Config, k, v)


async def test_w6_42_updating_user_mapping_via_reload_updates_linked_ids_without_restart(e2e_env, tmp_path, monkeypatch):
    bot, guild, db, refs = e2e_env
    alice_main = guild.add_member(111, "alice_main")
    alice_alt = guild.add_member(112, "alice_alt")
    _prepare_temp_configs(tmp_path, guild.id)

    snap = Config._snapshot_domain_attrs()
    orig_dir = Config.CONFIG_DIR
    try:
        monkeypatch.setattr(Config, "CONFIG_DIR", str(tmp_path))
        monkeypatch.setattr(Config, "TOKEN", "test-token")
        monkeypatch.setattr(Config, "DATABASE_URL", "postgresql://test/test")

        assert Config.get_linked_user_ids(alice_main.id) == (alice_main.id,)

        bot_path = tmp_path / "bot.json"
        bot_data = json.loads(bot_path.read_text(encoding="utf-8"))
        bot_data["user_mapping"] = {str(alice_alt.id): alice_main.id}
        bot_path.write_text(json.dumps(bot_data, ensure_ascii=False), encoding="utf-8")

        assert Config.reload() is True
        assert set(Config.get_linked_user_ids(alice_main.id)) == {alice_main.id, alice_alt.id}

        events_cog = EventsCog(bot)
        await events_cog.on_message(FakeMessage(42001, refs["general"], alice_alt, content="from newly linked alt"))
        main_row = await db.activity.get_user_data(alice_main.id, guild.id)
        assert main_row is not None and main_row["message_count"] == 1
        assert await db.activity.get_user_data(alice_alt.id, guild.id) is None
    finally:
        Config.CONFIG_DIR = orig_dir
        for k, v in snap.items():
            setattr(Config, k, v)


async def test_w6_43_dm_slash_commands_and_unknown_prefix_command_fail_safely(e2e_env, monkeypatch):
    bot, guild, _db, refs = e2e_env
    alice = guild.add_member(111, "alice")
    stats_cog = StatsCog(bot)

    dm_inter_top = FakeInteraction(guild, alice)
    monkeypatch.setattr(dm_inter_top, "guild", None)
    monkeypatch.setattr(dm_inter_top, "guild_id", None)
    await stats_cog.top.callback(stats_cog, dm_inter_top)
    assert len(dm_inter_top.replies) == 1
    assert dm_inter_top.replies[0]["ephemeral"] is True

    dm_inter_me = FakeInteraction(guild, alice)
    monkeypatch.setattr(dm_inter_me, "guild", None)
    monkeypatch.setattr(dm_inter_me, "guild_id", None)
    await stats_cog.me.callback(stats_cog, dm_inter_me)
    assert len(dm_inter_me.replies) == 1
    assert dm_inter_me.replies[0]["ephemeral"] is True

    sent = []

    async def fake_send(msg):
        sent.append(msg)

    ctx = SimpleNamespace(invoked_with="nonexistent", author=alice, guild=guild, send=fake_send)
    await IrisBot.on_command_error(bot, ctx, commands.CommandNotFound("Command \"nonexistent\" is not found"))
    assert sent == []


async def test_w6_44_slash_command_cooldowns_isolate_per_user_and_command_and_reset(e2e_env):
    bot, guild, db, refs = e2e_env
    alice = guild.add_member(99111, "alice_cd")
    bob = guild.add_member(99222, "bob_cd")
    await db.activity.record_message_activity(alice.id, guild.id, refs["general"].id, points=10.0)
    await db.activity.record_message_activity(bob.id, guild.id, refs["general"].id, points=10.0)

    stats_cog = StatsCog(bot)
    top_cmd = stats_cog.top
    me_cmd = stats_cog.me
    base_ts = datetime.datetime.now(datetime.UTC)

    async def run_checked(cmd, inter, **kwargs):
        try:
            await cmd._check_can_run(inter)
        except discord.app_commands.AppCommandError as err:
            await IrisBot._on_app_command_error(bot, inter, err)
            return False
        await cmd.callback(stats_cog, inter, **kwargs)
        return True

    i1 = FakeInteraction(guild, alice)
    i1.created_at = base_ts
    assert await run_checked(top_cmd, i1, timeframe="alltime") is True

    i2 = FakeInteraction(guild, alice)
    i2.created_at = base_ts + datetime.timedelta(seconds=2)
    assert await run_checked(top_cmd, i2, timeframe="alltime") is False
    assert i2.replies[0]["ephemeral"] is True

    i_me = FakeInteraction(guild, alice)
    i_me.created_at = base_ts + datetime.timedelta(seconds=2)
    assert await run_checked(me_cmd, i_me) is True

    i_bob = FakeInteraction(guild, bob)
    i_bob.created_at = base_ts + datetime.timedelta(seconds=2)
    assert await run_checked(top_cmd, i_bob, timeframe="alltime") is True

    i3 = FakeInteraction(guild, alice)
    i3.created_at = base_ts + datetime.timedelta(seconds=11)
    assert await run_checked(top_cmd, i3, timeframe="alltime") is True
