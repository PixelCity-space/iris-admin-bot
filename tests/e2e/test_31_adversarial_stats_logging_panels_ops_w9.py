"""Wave 9 Adversarial E2E Scenarios (20 - 42): Stats, Elites, Logging, Archive, Panels & Ops."""

import datetime
import io
import json
import shutil
from pathlib import Path
from types import SimpleNamespace

import discord
from PIL import Image

import main as entrypoint
from iris.config import Config, Messages
from iris.discord.cogs.admin import AdminCog
from iris.discord.cogs.analytics import AnalyticsCog
from iris.discord.cogs.archive import ArchiveCog
from iris.discord.cogs.elites import ElitesCog
from iris.discord.cogs.events import EventsCog
from iris.discord.cogs.export import ExportCog
from iris.discord.cogs.logging import LoggingCog
from iris.discord.cogs.reaction_roles import ReactionRolesCog
from iris.discord.cogs.stats import StatsCog
from tests.e2e.fakes import FakeInteraction, FakeMessage, move_member_voice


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


def _log_card_body_blocks(msg: FakeMessage) -> list[str]:
    container = msg.view.children[0]
    sep_indices = [idx for idx, item in enumerate(container.children) if isinstance(item, discord.ui.Separator)]
    if len(sep_indices) < 2:
        return []
    return [
        item.content
        for item in container.children[sep_indices[0] + 1 : sep_indices[1]]
        if isinstance(item, discord.ui.TextDisplay)
    ]


class _FakeEmoji:
    def __init__(self, emoji_id: int, name: str, animated: bool = False):
        self.id = emoji_id
        self.name = name
        self.animated = animated

    def __str__(self) -> str:
        prefix = "a" if self.animated else ""
        return f"<{prefix}:{self.name}:{self.id}>"


def _patch_clock(monkeypatch, now_dt: datetime.datetime) -> None:
    today = now_dt.date()
    for mod in (
        "iris.utils",
        "iris.db.repositories.activity",
        "iris.db.repositories.analytics",
        "iris.db.repositories.stats",
        "iris.db.repositories.voice",
        "iris.db.repositories.archive",
        "iris.services.activity",
        "iris.services.voice_tracker",
        "iris.services.inactivity",
        "iris.services.elites",
        "iris.services.exporter",
        "iris.discord.cogs.elites",
        "iris.discord.cogs.analytics",
        "iris.ui.spotlight",
    ):
        monkeypatch.setattr(f"{mod}.utc_now", lambda _d=now_dt: _d, raising=False)
        monkeypatch.setattr(f"{mod}.utc_today", lambda _t=today: _t, raising=False)


# ---------------------------------------------------------------------------
# Feature 5: Leaderboard navigation, /me math, user mapping & Elites (20 - 23)
# ---------------------------------------------------------------------------


async def test_w9_20_top_panel_cycles_alltime_weekly_monthly_alltime_and_tracks_active_button(e2e_env):
    bot, guild, _db, refs = e2e_env
    alice = guild.add_member(111, "alice")
    events_cog = EventsCog(bot)
    for i in range(5):
        await events_cog.on_message(FakeMessage(2000 + i, refs["general"], alice, content=f"msg {i}"))
    await bot.activity_tracker.buffer.flush()

    stats_cog = StatsCog(bot)
    inter_init = FakeInteraction(guild, alice, refs["general"])
    await stats_cog.top.callback(stats_cog, inter_init, timeframe="alltime")

    view_alltime = inter_init.replies[0]["view"]
    btns_init = {
        c.custom_id: c
        for c in _walk_components(view_alltime.children)
        if isinstance(c, discord.ui.Button) and c.custom_id
    }
    assert btns_init["top:alltime:alltime"].disabled is True
    assert btns_init["top:alltime:alltime"].style == discord.ButtonStyle.primary
    assert btns_init["top:alltime:weekly"].disabled is False

    inter_w = FakeInteraction(guild, alice, refs["general"], interaction_type=discord.InteractionType.component, data={"custom_id": "top:alltime:weekly"})
    await stats_cog.on_interaction(inter_w)
    btns_w = {
        c.custom_id: c
        for c in _walk_components(inter_w.edits[0]["view"].children)
        if isinstance(c, discord.ui.Button) and c.custom_id
    }
    assert btns_w["top:weekly:weekly"].disabled is True
    assert btns_w["top:weekly:weekly"].style == discord.ButtonStyle.primary
    assert btns_w["top:weekly:alltime"].disabled is False

    inter_m = FakeInteraction(guild, alice, refs["general"], interaction_type=discord.InteractionType.component, data={"custom_id": "top:weekly:monthly"})
    await stats_cog.on_interaction(inter_m)
    btns_m = {
        c.custom_id: c
        for c in _walk_components(inter_m.edits[0]["view"].children)
        if isinstance(c, discord.ui.Button) and c.custom_id
    }
    assert btns_m["top:monthly:monthly"].disabled is True
    assert btns_m["top:monthly:monthly"].style == discord.ButtonStyle.primary

    inter_back = FakeInteraction(guild, alice, refs["general"], interaction_type=discord.InteractionType.component, data={"custom_id": "top:monthly:alltime"})
    await stats_cog.on_interaction(inter_back)
    btns_back = {
        c.custom_id: c
        for c in _walk_components(inter_back.edits[0]["view"].children)
        if isinstance(c, discord.ui.Button) and c.custom_id
    }
    assert btns_back["top:alltime:alltime"].disabled is True
    assert btns_back["top:alltime:alltime"].style == discord.ButtonStyle.primary


async def test_w9_21_me_30d_daily_average_with_20d_old_burst_while_7d_chart_only_shows_today(e2e_env, monkeypatch):
    bot, guild, db, refs = e2e_env
    alice = guild.add_member(111, "alice")
    now = datetime.datetime(2026, 4, 21, 12, 0, tzinfo=datetime.UTC)
    _patch_clock(monkeypatch, now)
    monkeypatch.setattr(Config, "SOCIAL_STATS_DAYS", 30)

    old_day = (now - datetime.timedelta(days=20)).date()
    async with db.pool.acquire() as conn:
        await conn.execute(
            "INSERT INTO daily_stats (user_id, guild_id, channel_id, date, messages, points) VALUES ($1, $2, $3, $4, 30, 30.0)",
            alice.id,
            guild.id,
            refs["general"].id,
            old_day,
        )

    events_cog = EventsCog(bot)
    for i in range(6):
        await events_cog.on_message(FakeMessage(2100 + i, refs["general"], alice, content=f"today {i}"))
    await bot.activity_tracker.buffer.flush()

    bundle = await db.stats.get_user_profile_bundle(alice.id, guild.id, social_days=30, chart_days=7)
    assert bundle is not None
    assert bundle["monthly_messages"] == 36
    assert abs((bundle["monthly_messages"] / 30) - 1.2) < 1e-6
    assert len(bundle["daily_activity"]) == 1

    stats_cog = StatsCog(bot)
    inter = FakeInteraction(guild, alice, refs["general"])
    await stats_cog.me.callback(stats_cog, inter)
    assert len(inter.replies) == 1
    assert inter.replies[0]["file"] is not None
    raw = inter.replies[0]["file"].fp.getvalue()
    with Image.open(io.BytesIO(raw)) as img:
        assert img.format == "PNG"


async def test_w9_22_alt_only_activity_resolves_to_main_in_me_and_top(e2e_env, monkeypatch):
    bot, guild, _db, refs = e2e_env
    main_u = guild.add_member(111, "MainHero")
    alt_u = guild.add_member(112, "AltShadow")
    monkeypatch.setattr(Config, "USER_MAPPING", {alt_u.id: main_u.id})

    events_cog = EventsCog(bot)
    for i in range(5):
        await events_cog.on_message(FakeMessage(2200 + i, refs["general"], alt_u, content=f"alt work {i}"))
    await bot.activity_tracker.buffer.flush()

    lb_rows, _ = await bot.engine.get_leaderboard(guild, timeframe="alltime")
    assert len(lb_rows) == 1
    assert lb_rows[0].user_id == main_u.id
    assert lb_rows[0].messages == 5

    stats_cog = StatsCog(bot)
    inter_me = FakeInteraction(guild, main_u, refs["general"])
    await stats_cog.me.callback(stats_cog, inter_me)
    assert inter_me.replies[0]["file"] is not None

    inter_top = FakeInteraction(guild, alt_u, refs["general"])
    await stats_cog.top.callback(stats_cog, inter_top, timeframe="alltime")
    all_texts = "\n".join(
        t.content for t in _walk_components(inter_top.replies[0]["view"].children) if isinstance(t, discord.ui.TextDisplay)
    )
    assert main_u.mention in all_texts
    assert alt_u.mention not in all_texts
    assert "Ü: 5" in all_texts


async def test_w9_23_elites_single_eligible_participant_omits_runner_up_and_tags_weekly_leader(e2e_env):
    bot, guild, db, refs = e2e_env
    alice = guild.add_member(111, "alice")
    bob = guild.add_member(112, "bob", roles=[guild.default_role, refs["r_s1"]])
    now = datetime.datetime.now(datetime.UTC)

    async with db.pool.acquire() as conn:
        await conn.execute(
            "INSERT INTO daily_stats (user_id, guild_id, channel_id, date, spotify_minutes) VALUES ($1, $2, 0, $3, 120)",
            alice.id,
            guild.id,
            now.date(),
        )
        await conn.execute(
            "INSERT INTO daily_stats (user_id, guild_id, channel_id, date, spotify_minutes) VALUES ($1, $2, 0, $3, 300)",
            bob.id,
            guild.id,
            now.date(),
        )

    elites_cog = ElitesCog(bot)
    inter = FakeInteraction(guild, alice, refs["general"])
    await elites_cog.elites.callback(elites_cog, inter)
    body = "\n".join(
        t.content for t in _walk_components(inter.replies[0]["view"].children) if isinstance(t, discord.ui.TextDisplay)
    )
    assert "**alice**" in body
    assert Messages.WEEKLY_LEADING_TAG in body
    assert "bob" not in body
    assert "╰" not in body


# ---------------------------------------------------------------------------
# Feature 6: Audit log edge cases & archive pruning/filtering (24 - 27)
# ---------------------------------------------------------------------------


async def test_w9_24_cached_empty_message_delete_should_not_emit_hollow_card(e2e_env):
    bot, guild, _db, refs = e2e_env
    alice = guild.add_member(111, "alice")
    empty_msg = FakeMessage(9240, refs["general"], alice, content="", attachments=[])

    log_cog = LoggingCog(bot)
    await log_cog.on_raw_message_delete(
        SimpleNamespace(guild_id=guild.id, channel_id=refs["general"].id, message_id=9240, cached_message=empty_msg)
    )

    assert len(refs["logs"].messages) == 1
    body_blocks = _log_card_body_blocks(refs["logs"].messages[0])
    assert len(body_blocks) > 0, (
        "Cached message delete with empty content/attachments emitted a hollow log card with zero body fields"
    )
    assert Messages.LOG_EMPTY_CONTENT in "\n".join(body_blocks)


class _FakeCategory:
    def __init__(self, cid: int, name: str):
        self.id = cid
        self.name = name

    def __str__(self) -> str:
        return self.name


async def test_w9_25_channel_category_only_move_logs_category_change_with_moderator(e2e_env):
    bot, guild, _db, refs = e2e_env
    mod = guild.add_member(505, "move_mod")
    cat_old = _FakeCategory(6001, "Old")
    cat_new = _FakeCategory(6002, "Active")
    ch_before = guild.add_channel(6010, "support", channel_type=discord.ChannelType.text, category=cat_old)
    ch_after = SimpleNamespace(
        id=ch_before.id,
        name="support",
        mention=ch_before.mention,
        guild=guild,
        category=cat_new,
        nsfw=False,
        slowmode_delay=0,
        topic=None,
    )
    guild.audit_entries = [
        SimpleNamespace(
            action=discord.AuditLogAction.channel_update,
            target=SimpleNamespace(id=ch_before.id),
            user=mod,
            created_at=datetime.datetime.now(datetime.UTC),
        )
    ]

    log_cog = LoggingCog(bot)
    await log_cog.on_guild_channel_update(ch_before, ch_after)

    assert len(refs["logs"].messages) == 1
    text = "\n".join(_log_card_texts(refs["logs"].messages[0]))
    assert "Old" in text and "Active" in text
    assert f"@{mod.name}" in text and str(mod.id) in text


async def test_w9_26_log_bots_false_suppresses_bot_ban_unban_voice_and_archive_edit(e2e_env, monkeypatch):
    bot, guild, db, refs = e2e_env
    target_bot = guild.add_member(888, "helper_bot", bot=True)
    monkeypatch.setattr(Config, "LOGGING", {**Config.LOGGING, "log_bots": False})

    log_cog = LoggingCog(bot)
    await log_cog.on_member_ban(guild, target_bot)
    await log_cog.on_member_unban(guild, target_bot)
    before_v, after_v = move_member_voice(target_bot, refs["voice1"])
    await log_cog.on_voice_state_update(target_bot, before_v, after_v)
    before_v2, after_v2 = move_member_voice(target_bot, None)
    await log_cog.on_voice_state_update(target_bot, before_v2, after_v2)

    assert len(refs["logs"].messages) == 0

    now = datetime.datetime.now(datetime.UTC)
    await db.archive.insert_message(9260, guild.id, refs["general"].id, target_bot.id, target_bot.name, True, "bot init", "", now)
    cached_bot_msg = FakeMessage(9260, refs["general"], target_bot, content="bot edited")
    archive_cog = ArchiveCog(bot)
    await archive_cog.on_raw_message_edit(
        SimpleNamespace(guild_id=guild.id, channel_id=refs["general"].id, message_id=9260, cached_message=cached_bot_msg, data={"content": "bot edited"})
    )
    row = await db.archive.get_message(9260)
    assert row is not None and row["content"] == "bot init"


async def test_w9_27_archive_prune_loop_skips_when_archive_disabled_despite_short_retention(e2e_env, monkeypatch):
    bot, guild, db, refs = e2e_env
    alice = guild.add_member(111, "alice")
    old_ts = datetime.datetime.now(datetime.UTC) - datetime.timedelta(days=60)
    await db.archive.insert_message(9270, guild.id, refs["general"].id, alice.id, alice.name, False, "keep me", "", old_ts)

    monkeypatch.setattr(
        Config,
        "LOGGING",
        {**Config.LOGGING, "archive": {"enabled": False, "retention_days": 7, "historical_sync": {"enabled": False}}},
    )
    archive_cog = ArchiveCog(bot)
    await archive_cog.prune_archive_loop.coro(archive_cog)

    assert await db.archive.get_message(9270) is not None


# ---------------------------------------------------------------------------
# Feature 7: Reaction role styles, display options, animated emoji & guards (28 - 32)
# ---------------------------------------------------------------------------


async def test_w9_28_reaction_role_button_style_aliases_map_to_discord_button_styles(e2e_env, monkeypatch):
    bot, guild, _db, refs = e2e_env
    roles = [guild.add_role(7000 + i, name) for i, name in enumerate(["G", "R", "B", "Gr", "Gy"])]
    styles = ["green", "red", "blurple", "gray", "grey"]
    monkeypatch.setattr(
        Config,
        "REACTION_ROLES",
        [
            {
                "identifier": "style_alias_panel",
                "channel_id": refs["general"].id,
                "mode": "buttons",
                "mappings": [
                    {"role_id": roles[i].id, "label": roles[i].name, "style": styles[i]} for i in range(5)
                ],
            }
        ],
    )

    cog = ReactionRolesCog(bot)
    await cog.service.init_panels()

    msg = refs["general"].messages[0]
    btns = [c for c in _walk_components(msg.view.children) if isinstance(c, discord.ui.Button)]
    assert [b.style for b in btns] == [
        discord.ButtonStyle.success,
        discord.ButtonStyle.danger,
        discord.ButtonStyle.primary,
        discord.ButtonStyle.secondary,
        discord.ButtonStyle.secondary,
    ]


async def test_w9_29_reaction_panel_show_list_false_omits_legend_while_syncing_reactions(e2e_env, monkeypatch):
    bot, guild, _db, refs = e2e_env
    r1 = guild.add_role(7101, "Alpha")
    r2 = guild.add_role(7102, "Beta")
    monkeypatch.setattr(
        Config,
        "REACTION_ROLES",
        [
            {
                "identifier": "no_legend_panel",
                "channel_id": refs["general"].id,
                "mode": "reactions",
                "title": "Hidden Legend",
                "description": "Click an emoji below.",
                "show_list": False,
                "list_quote": False,
                "mappings": [
                    {"role_id": r1.id, "label": "Alpha", "emoji": "🔥"},
                    {"role_id": r2.id, "label": "Beta", "emoji": "❄️"},
                ],
            }
        ],
    )

    cog = ReactionRolesCog(bot)
    await cog.service.init_panels()

    msg = refs["general"].messages[0]
    assert len(msg.reactions_added) == 2
    rendered = "\n".join(
        t.content for t in _walk_components(msg.view.children) if isinstance(t, discord.ui.TextDisplay)
    )
    assert r1.mention not in rendered and r2.mention not in rendered
    assert "Alpha" not in rendered and "Beta" not in rendered


async def test_w9_30_reaction_panel_resolves_emoji_name_to_animated_guild_emoji_and_assigns_role(e2e_env, monkeypatch):
    bot, guild, _db, refs = e2e_env
    alice = guild.add_member(111, "alice")
    party_role = guild.add_role(7201, "PartyTime")
    anim_emoji = _FakeEmoji(77777, "party", animated=True)
    guild.emojis.append(anim_emoji)

    monkeypatch.setattr(
        Config,
        "REACTION_ROLES",
        [
            {
                "identifier": "anim_emoji_panel",
                "channel_id": refs["general"].id,
                "mode": "reactions",
                "mappings": [{"role_id": party_role.id, "label": "Party", "emoji_name": "party"}],
            }
        ],
    )

    cog = ReactionRolesCog(bot)
    await cog.service.init_panels()

    msg = refs["general"].messages[0]
    assert len(msg.reactions_added) == 1
    assert str(msg.reactions_added[0]) == "<a:party:77777>"
    assert msg.reactions_added[0].animated is True

    await cog.on_raw_reaction_add(
        SimpleNamespace(
            guild_id=guild.id,
            channel_id=refs["general"].id,
            message_id=msg.id,
            user_id=alice.id,
            member=alice,
            emoji=discord.PartialEmoji(name="party", id=77777, animated=True),
        )
    )
    assert party_role in alice.roles


async def test_w9_31_raw_reaction_on_regular_non_panel_message_ignored(e2e_env, monkeypatch):
    bot, guild, _db, refs = e2e_env
    alice = guild.add_member(111, "alice")
    r_star = guild.add_role(7301, "Star")
    monkeypatch.setattr(
        Config,
        "REACTION_ROLES",
        [
            {
                "identifier": "panel_star",
                "channel_id": refs["general"].id,
                "mode": "reactions",
                "mappings": [{"role_id": r_star.id, "label": "Star", "emoji": "⭐"}],
            }
        ],
    )

    cog = ReactionRolesCog(bot)
    await cog.service.init_panels()

    regular_msg = await refs["general"].send("just a regular post")
    await cog.on_raw_reaction_add(
        SimpleNamespace(
            guild_id=guild.id,
            channel_id=refs["general"].id,
            message_id=regular_msg.id,
            user_id=alice.id,
            member=alice,
            emoji=discord.PartialEmoji(name="⭐"),
        )
    )
    assert r_star not in alice.roles


async def test_w9_32_reaction_role_button_in_dm_guild_none_replies_ephemeral_generic_error(e2e_env, monkeypatch):
    bot, guild, _db, _refs = e2e_env
    dm_user = SimpleNamespace(id=111, name="alice", mention="<@111>", bot=False)
    cog = ReactionRolesCog(bot)

    inter = FakeInteraction(guild, dm_user, interaction_type=discord.InteractionType.component, data={"custom_id": "rr_btn:4001"})
    monkeypatch.setattr(inter, "guild", None)
    monkeypatch.setattr(inter, "guild_id", None)
    await cog.on_interaction(inter)

    assert len(inter.replies) == 1
    assert inter.replies[0]["ephemeral"] is True
    assert inter.replies[0]["content"] == Messages.RR_ERROR_GENERIC


# ---------------------------------------------------------------------------
# Feature 8: Bootstrap CLI, Exporter, Analysis alltime & Admin /sync auth (33 - 36)
# ---------------------------------------------------------------------------


def test_w9_33_init_local_configs_preserves_existing_until_force_true(tmp_path, monkeypatch):
    real_root = Path(Config.ROOT_DIR)
    (tmp_path / ".env.example").write_text((real_root / ".env.example").read_text(encoding="utf-8"), encoding="utf-8")
    cfg_dst = tmp_path / "config"
    cfg_dst.mkdir()
    for src in (real_root / "config").glob("*.example.json"):
        shutil.copyfile(src, cfg_dst / src.name)

    custom_bot = cfg_dst / "bot.json"
    custom_bot.write_text('{"custom_keep": 123}', encoding="utf-8")

    created, skipped = entrypoint.init_local_configs(tmp_path, force=False)
    assert custom_bot in skipped
    assert json.loads(custom_bot.read_text(encoding="utf-8")) == {"custom_keep": 123}
    assert (tmp_path / ".env") in created

    created2, skipped2 = entrypoint.init_local_configs(tmp_path, force=True)
    assert custom_bot in created2
    assert skipped2 == []
    overwritten = json.loads(custom_bot.read_text(encoding="utf-8"))
    assert "custom_keep" not in overwritten and "channels" in overwritten


async def test_w9_34_export_server_sorts_uncategorized_then_categories_and_marks_private_roles(e2e_env):
    bot, guild, _db, refs = e2e_env
    owner = guild.add_member(1, "owner")
    r_vip = guild.add_role(7401, "VIP")
    cat_a = guild.add_channel(7410, "Category A", channel_type=discord.ChannelType.category, position=1)
    cat_b = guild.add_channel(7411, "Category B", channel_type=discord.ChannelType.category, position=2)
    ch_uncat = guild.add_channel(7420, "lobby-uncat", channel_type=discord.ChannelType.text, category=None, position=0)
    ch_a = guild.add_channel(7421, "alpha-room", channel_type=discord.ChannelType.text, category=cat_a, position=0)
    ch_priv = guild.add_channel(7422, "vip-lounge", channel_type=discord.ChannelType.text, category=cat_b, position=0)
    ch_priv.overwrites[guild.default_role] = discord.PermissionOverwrite(view_channel=False)
    ch_priv.overwrites[r_vip] = discord.PermissionOverwrite(view_channel=True)

    cog = ExportCog(bot)
    inter = FakeInteraction(guild, owner, refs["general"])
    await cog.export_data.callback(cog, inter, section="server", days=30)

    assert len(inter.replies) == 1
    assert inter.replies[0]["file"] is not None
    payload = json.loads(inter.replies[0]["file"].fp.getvalue().decode("utf-8"))
    channels = payload["server"]["channels"]
    names = [c["name"] for c in channels]
    assert names.index(ch_uncat.name) < names.index(ch_a.name) < names.index(ch_priv.name)

    priv_entry = next(c for c in channels if c["id"] == ch_priv.id)
    assert priv_entry["visibility"] == "private"
    assert any(r["id"] == r_vip.id for r in priv_entry["allowed_roles"])


async def test_w9_35_server_analysis_alltime_renders_valid_png_for_all_four_chart_types(e2e_env):
    bot, guild, db, refs = e2e_env
    alice = guild.add_member(111, "alice")
    bob = guild.add_member(112, "bob")
    now = datetime.datetime.now(datetime.UTC)
    today = now.date()
    await db.archive.insert_message(9351, guild.id, refs["general"].id, alice.id, alice.name, False, "peak 1", "", now - datetime.timedelta(hours=1))
    await db.archive.insert_message(9352, guild.id, refs["admin"].id, bob.id, bob.name, False, "peak 2", "", now - datetime.timedelta(hours=3))
    async with db.pool.acquire() as conn:
        await conn.execute(
            "INSERT INTO daily_stats (user_id, guild_id, channel_id, date, messages, voice_minutes, game_minutes, spotify_minutes, stream_minutes, points) "
            "VALUES ($1, $2, $3, $4, 40, 90, 60, 45, 30, 250.0)",
            alice.id,
            guild.id,
            refs["general"].id,
            today,
        )
        await conn.execute(
            "INSERT INTO daily_stats (user_id, guild_id, channel_id, date, messages, voice_minutes, points) VALUES ($1, $2, $3, $4, 15, 25, 40.0)",
            bob.id,
            guild.id,
            refs["admin"].id,
            today - datetime.timedelta(days=10),
        )
        await conn.execute(
            "INSERT INTO voice_sessions (user_id, guild_id, channel_id, start_time, duration_minutes, is_streaming) VALUES ($1, $2, $3, $4, 45, FALSE)",
            alice.id,
            guild.id,
            refs["voice1"].id,
            datetime.datetime.now(datetime.UTC) - datetime.timedelta(hours=2),
        )

    analytics_cog = AnalyticsCog(bot)
    for chart_type in ("peak", "voice", "dedication", "text_channels"):
        inter = FakeInteraction(guild, alice, refs["general"])
        await analytics_cog.server_analysis.callback(analytics_cog, inter, type=chart_type, timeframe="alltime")
        assert len(inter.replies) == 1
        assert inter.replies[0]["file"] is not None
        raw = inter.replies[0]["file"].fp.getvalue()
        with Image.open(io.BytesIO(raw)) as img:
            assert img.format == "PNG"


async def test_w9_36_non_owner_admin_fails_sync_slash_check_while_owner_succeeds(e2e_env):
    bot, guild, _db, refs = e2e_env
    admin_role = guild.add_role(8001, "GuildAdmin", permissions=discord.Permissions(administrator=True))
    guild_admin = guild.add_member(444, "guild_admin", roles=[guild.default_role, admin_role])
    owner = guild.add_member(1, "owner", roles=[guild.default_role, admin_role])

    admin_cog = AdminCog(bot)
    owner_check = admin_cog.sync_slash.checks[0]

    inter_admin = FakeInteraction(guild, guild_admin, refs["general"])
    inter_admin.client = bot
    assert await owner_check(inter_admin) is False

    inter_owner = FakeInteraction(guild, owner, refs["general"])
    inter_owner.client = bot
    assert await owner_check(inter_owner) is True

    for mode in ("guild", "copy", "global"):
        inter = FakeInteraction(guild, owner, refs["general"])
        inter.client = bot
        await admin_cog.sync_slash.callback(admin_cog, inter, mode=mode)
        assert len(inter.replies) == 1


# ---------------------------------------------------------------------------
# Feature 9: Alt-triggered inactivity promotion & returned_at (37)
# ---------------------------------------------------------------------------


async def test_w9_37_alt_message_promotes_main_stage1_to_stage2_and_marks_returned_at(e2e_env, monkeypatch):
    bot, guild, db, refs = e2e_env
    main_u = guild.add_member(111, "Main", roles=[guild.default_role, refs["r_s1"]])
    alt_u = guild.add_member(112, "Alt", roles=[guild.default_role, refs["r_s2"]])
    monkeypatch.setattr(Config, "USER_MAPPING", {alt_u.id: main_u.id})

    old_ts = datetime.datetime.now(datetime.UTC) - datetime.timedelta(days=20)
    async with db.pool.acquire() as conn:
        await conn.execute(
            "INSERT INTO user_activity (user_id, guild_id, last_active, returned_at) VALUES ($1, $2, $3, NULL)",
            main_u.id,
            guild.id,
            old_ts,
        )

    events_cog = EventsCog(bot)
    await events_cog.on_message(FakeMessage(3700, refs["general"], alt_u, content="I am back via alt!"))
    await bot.activity_tracker.buffer.flush()

    assert refs["r_s2"] in main_u.roles and refs["r_s1"] not in main_u.roles
    assert refs["r_s2"] in alt_u.roles
    row = await db.activity.get_user_data(main_u.id, guild.id)
    assert row is not None and row["returned_at"] is not None


# ---------------------------------------------------------------------------
# Feature 10 & Extra: Duplicate-edit isolation, deleted VC recovery, threads & logs (38 - 42)
# ---------------------------------------------------------------------------


async def test_w9_38_edit_of_duplicate_blocked_message_does_not_retroactively_score(e2e_env, monkeypatch):
    bot, guild, db, refs = e2e_env
    alice = guild.add_member(111, "alice")
    t0 = datetime.datetime(2026, 4, 21, 14, 0, 0, tzinfo=datetime.UTC)
    _patch_clock(monkeypatch, t0)

    events_cog = EventsCog(bot)
    archive_cog = ArchiveCog(bot)
    m1 = FakeMessage(3801, refs["general"], alice, content="hi")
    m2 = FakeMessage(3802, refs["general"], alice, content="hi")

    await events_cog.on_message(m1)
    await archive_cog.on_message(m1)

    _patch_clock(monkeypatch, t0 + datetime.timedelta(seconds=2))
    await events_cog.on_message(m2)
    await archive_cog.on_message(m2)
    await bot.activity_tracker.buffer.flush()
    await bot.archive.flush()

    async with db.pool.acquire() as conn:
        row_before = await conn.fetchrow(
            "SELECT messages, points FROM daily_stats WHERE user_id = $1 AND guild_id = $2", alice.id, guild.id
        )
    assert row_before["messages"] == 1

    _patch_clock(monkeypatch, t0 + datetime.timedelta(seconds=3))
    m2_edited = FakeMessage(3802, refs["general"], alice, content="actually here is a long detailed update about the release")
    await archive_cog.on_raw_message_edit(
        SimpleNamespace(
            guild_id=guild.id,
            channel_id=refs["general"].id,
            message_id=3802,
            cached_message=m2_edited,
            data={"content": m2_edited.content},
        )
    )

    async with db.pool.acquire() as conn:
        row_after = await conn.fetchrow(
            "SELECT messages, points FROM daily_stats WHERE user_id = $1 AND guild_id = $2", alice.id, guild.id
        )
    assert row_after["messages"] == 1
    assert row_after["points"] == row_before["points"]

    archived = await db.archive.get_message(3802)
    assert archived is not None and "long detailed update" in archived["content"]


async def test_w9_39_startup_reconciliation_finalizes_persisted_voice_sessions_when_channel_deleted(e2e_env, monkeypatch):
    bot, guild, db, _refs = e2e_env
    alice = guild.add_member(111, "alice")
    bob = guild.add_member(112, "bob")

    now = datetime.datetime(2026, 4, 21, 16, 0, tzinfo=datetime.UTC)
    started = now - datetime.timedelta(minutes=30)
    _patch_clock(monkeypatch, now)
    monkeypatch.setattr("iris.discord.cogs.events.utc_now", lambda: now)

    deleted_vc_id = 99999
    assert guild.get_channel(deleted_vc_id) is None

    await db.voice.start_voice_session(alice.id, guild.id, deleted_vc_id, started, 1.0, False, None, is_qualified=True)
    await db.voice.start_voice_session(bob.id, guild.id, deleted_vc_id, started, 1.0, False, None, is_qualified=True)

    events_cog = EventsCog(bot)
    await events_cog.on_ready()

    remaining = await db.voice.get_active_voice_sessions()
    assert (guild.id, alice.id) not in remaining
    assert (guild.id, bob.id) not in remaining

    async with db.pool.acquire() as conn:
        for user in (alice, bob):
            stat = await conn.fetchrow(
                "SELECT voice_minutes FROM daily_stats WHERE user_id = $1 AND guild_id = $2", user.id, guild.id
            )
            assert stat is not None and stat["voice_minutes"] >= 29.9


async def test_w9_40_startup_sync_creates_basic_member_role_with_hex_color_and_persists_id(e2e_env, tmp_path, monkeypatch):
    bot, guild, _db, _refs = e2e_env
    shutil.copytree(Config.CONFIG_DIR, tmp_path, dirs_exist_ok=True)
    bot_path = tmp_path / "bot.json"
    bot_data = json.loads(bot_path.read_text(encoding="utf-8"))
    bot_data["channels"]["guild_id"] = guild.id
    bot_data["roles"]["stage_1_id"] = 3001
    bot_data["roles"]["stage_2_id"] = 3002
    bot_data["roles"]["basic_member_role_id"] = 0
    bot_path.write_text(json.dumps(bot_data, ensure_ascii=False), encoding="utf-8")

    orig_dir = Config.CONFIG_DIR
    try:
        monkeypatch.setattr(Config, "CONFIG_DIR", str(tmp_path))
        monkeypatch.setattr(Config, "BASIC_MEMBER_ROLE_ID", 0)
        monkeypatch.setattr(
            Config,
            "ROLE_SYNC",
            {
                **Config.ROLE_SYNC,
                "basic_member": {"enabled": True, "name": "Member", "color": "0x38BDF8"},
            },
        )
        events_cog = EventsCog(bot)
        await events_cog.on_ready()

        created_role = discord.utils.get(guild.roles, name="Member")
        assert created_role is not None
        assert created_role.color.value == 0x38BDF8
        assert created_role.id == Config.BASIC_MEMBER_ROLE_ID
    finally:
        Config.CONFIG_DIR = orig_dir


async def test_w9_41_thread_message_300_chars_and_attachment_records_thread_id_and_media_bonus(e2e_env):
    bot, guild, db, refs = e2e_env
    alice = guild.add_member(111, "alice")
    thread = guild.add_channel(1099, "release-thread", channel_type=discord.ChannelType.public_thread)
    thread.parent_id = refs["general"].id
    thread.parent = refs["general"]

    events_cog = EventsCog(bot)
    att = SimpleNamespace(url="https://cdn.example.com/spec.png", filename="spec.png", id=94101)
    diverse_text = " ".join(f"word{i:03d}" for i in range(45))  # >300 unique chars without char-repeat collapsing
    await events_cog.on_message(FakeMessage(4100, thread, alice, content=diverse_text, attachments=[att]))
    await bot.activity_tracker.buffer.flush()

    async with db.pool.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT channel_id, messages, media_count, points FROM daily_stats WHERE user_id = $1 AND guild_id = $2",
            alice.id,
            guild.id,
        )
    assert row is not None
    assert row["channel_id"] == thread.id
    assert row["messages"] == 1
    assert row["media_count"] == 1
    assert row["points"] > Config.POINTS_MESSAGE_BASE + Config.POINTS_MEDIA_BONUS


async def test_w9_42_export_logs_days_1_filters_out_2_day_old_stream(e2e_env):
    bot, guild, db, refs = e2e_env
    owner = guild.add_member(1, "owner")
    alice = guild.add_member(111, "alice")
    now = datetime.datetime.now(datetime.UTC)
    two_days_ago = (now - datetime.timedelta(days=2)).replace(tzinfo=None)
    one_hour_ago = (now - datetime.timedelta(hours=1)).replace(tzinfo=None)

    async with db.pool.acquire() as conn:
        await conn.execute(
            "INSERT INTO voice_sessions (user_id, guild_id, channel_id, start_time, duration_minutes, is_streaming, stream_detail) "
            "VALUES ($1, $2, $3, $4, 30, TRUE, 'OldStream')",
            alice.id,
            guild.id,
            refs["voice1"].id,
            two_days_ago,
        )
        await conn.execute(
            "INSERT INTO voice_sessions (user_id, guild_id, channel_id, start_time, duration_minutes, is_streaming, stream_detail) "
            "VALUES ($1, $2, $3, $4, 45, TRUE, 'FreshStream')",
            alice.id,
            guild.id,
            refs["voice1"].id,
            one_hour_ago,
        )

    cog = ExportCog(bot)
    inter = FakeInteraction(guild, owner, refs["general"])
    await cog.export_data.callback(cog, inter, section="logs", days=1)

    payload = json.loads(inter.replies[0]["file"].fp.getvalue().decode("utf-8"))
    streams = payload["logs"]["streams"]
    assert len(streams) == 1
    assert streams[0]["detail"] == "FreshStream" or "FreshStream" in json.dumps(streams[0])
