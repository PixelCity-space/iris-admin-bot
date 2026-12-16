"""Edge E2E Scenario Suite Part 2 (Scenarios 25-45): Stats, Elites, Panels, Notifications & Audit."""

import datetime
import json
import logging
from types import SimpleNamespace

import discord
import pytest

from iris.config import Config, Messages
from iris.discord.cogs.analytics import AnalyticsCog
from iris.discord.cogs.archive import ArchiveCog
from iris.discord.cogs.boost import BoostCog
from iris.discord.cogs.elites import ElitesCog
from iris.discord.cogs.events import EventsCog
from iris.discord.cogs.export import ExportCog
from iris.discord.cogs.logging import LoggingCog
from iris.discord.cogs.reaction_roles import ReactionRolesCog
from iris.discord.cogs.stats import StatsCog
from iris.ui.spotlight import ModernElitesView
from iris.ui.views import ModernLeaderboardView, ModernProfileView
from tests.e2e.fakes import FakeInteraction, FakeMessage, move_member_voice


def _walk_components(items):
    out = []
    for item in items:
        out.append(item)
        children = getattr(item, "children", None)
        if children:
            out.extend(_walk_components(children))
    return out


# ---------------------------------------------------------------------------
# Feature: Leaderboards, Profiles, Charts & Owner Exports (25 - 30)
# ---------------------------------------------------------------------------


async def test_edge_25_slash_top_cooldown_blocks_spam_while_buttons_still_work(e2e_env):
    bot, guild, db, refs = e2e_env
    alice = guild.add_member(111, "alice")
    await db.activity.record_message_activity(alice.id, guild.id, refs["general"].id, points=25.0)
    cog = StatsCog(bot)

    t_now = datetime.datetime.now(datetime.UTC)
    inter1 = FakeInteraction(guild, alice)
    inter1.created_at = t_now
    for chk in cog.top.checks:
        assert await chk(inter1)
    await cog.top.callback(cog, inter1, timeframe="alltime")
    assert len(inter1.replies) == 1

    inter2 = FakeInteraction(guild, alice)
    inter2.created_at = t_now + datetime.timedelta(seconds=2)
    with pytest.raises(discord.app_commands.CommandOnCooldown):
        for chk in cog.top.checks:
            await chk(inter2)

    # Button interaction on first reply still works cleanly despite slash cooldown.
    btn_inter = FakeInteraction(
        guild, alice, interaction_type=discord.InteractionType.component, data={"custom_id": f"top:{alice.id}:weekly"}
    )
    await cog.on_interaction(btn_inter)
    assert len(btn_inter.edits) == 1 and isinstance(btn_inter.edits[0]["view"], ModernLeaderboardView)


async def test_edge_26_show_me_button_always_opens_clicking_users_own_profile(e2e_env):
    bot, guild, db, refs = e2e_env
    alice = guild.add_member(111, "alice", display_name="AliceOne")
    bob = guild.add_member(222, "bob", display_name="BobTwo")
    await db.activity.record_message_activity(alice.id, guild.id, refs["general"].id, points=100.0)
    await db.activity.record_message_activity(bob.id, guild.id, refs["general"].id, points=15.0)

    cog = StatsCog(bot)
    bob_click = FakeInteraction(
        guild, bob, interaction_type=discord.InteractionType.component, data={"custom_id": f"top:{alice.id}:show_me"}
    )
    await cog.on_interaction(bob_click)

    view = bob_click.replies[0]["view"]
    assert isinstance(view, ModernProfileView)
    texts = [getattr(c, "content", "") for c in _walk_components(view.children) if hasattr(c, "content")]
    assert any("BobTwo" in t for t in texts)
    assert not any("AliceOne" in t for t in texts)


async def test_edge_27_me_during_streaming_merges_buffered_chat_and_live_voice_into_chart(e2e_env, monkeypatch):
    bot, guild, db, refs = e2e_env
    alice = guild.add_member(111, "alice", display_name="AliceStream")
    bob = guild.add_member(222, "bob")
    events_cog = EventsCog(bot)
    stats_cog = StatsCog(bot)

    t0 = datetime.datetime.now(datetime.UTC) - datetime.timedelta(minutes=10)
    monkeypatch.setattr("iris.services.voice_tracker.utc_now", lambda: t0)

    await db.activity.record_message_activity(alice.id, guild.id, refs["general"].id, points=20.0)

    await events_cog.cog_load()
    try:
        await events_cog.on_message(FakeMessage(92701, refs["general"], alice, content="live chat buffered"))
        move_member_voice(bob, refs["voice1"])
        b, a = move_member_voice(alice, refs["voice1"], self_stream=True)
        await bot.voice_tracker.handle_voice_state_update(alice, b, a)

        inter = FakeInteraction(guild, alice)
        await stats_cog.me.callback(stats_cog, inter)

        reply = inter.replies[0]
        assert isinstance(reply["view"], ModernProfileView)
        assert reply["file"] is not None and reply["file"].filename == "chart.png"
        assert reply["file"].fp.read()[:8] == b"\x89PNG\r\n\x1a\n"
        # Buffered message was flushed as part of /me preparation.
        row = await db.activity.get_user_data(alice.id, guild.id)
        assert row["message_count"] == 2
    finally:
        await events_cog.cog_unload()


async def test_edge_28_empty_server_analysis_is_not_cached_before_data_arrives(e2e_env):
    bot, guild, db, refs = e2e_env
    alice = guild.add_member(111, "alice")
    cog = AnalyticsCog(bot)

    inter1 = FakeInteraction(guild, alice)
    await cog.server_analysis.callback(cog, inter1, type="peak", timeframe="7")
    assert inter1.replies[0]["content"] == Messages.LB_EMPTY

    await db.archive.insert_message(
        92801, guild.id, refs["general"].id, alice.id, alice.name, False, "first!", "", datetime.datetime.now(datetime.UTC)
    )
    inter2 = FakeInteraction(guild, alice)
    await cog.server_analysis.callback(cog, inter2, type="peak", timeframe="7")
    assert inter2.replies[0]["file"] is not None
    assert inter2.replies[0]["file"].filename == "peak_heatmap.png"


async def test_edge_29_deleted_channel_and_departed_user_safe_in_analysis_and_export(e2e_env):
    bot, guild, db, refs = e2e_env
    owner = guild.add_member(1, "owner")
    now = datetime.datetime.now(datetime.UTC)

    deleted_ch_id = 999888
    departed_uid = 777666
    await db.voice.start_voice_session(departed_uid, guild.id, deleted_ch_id, now - datetime.timedelta(minutes=25), 2.0, True, "Stream")
    await db.voice.finalize_voice_session_tx(departed_uid, guild.id, deleted_ch_id, now, 2.0, True, "Stream", True)

    analytics_cog = AnalyticsCog(bot)
    inter_ana = FakeInteraction(guild, owner)
    await analytics_cog.server_analysis.callback(analytics_cog, inter_ana, type="voice", timeframe="30")
    assert inter_ana.replies[0]["file"] is not None

    export_cog = ExportCog(bot)
    inter_exp = FakeInteraction(guild, owner)
    await export_cog.export_data.callback(export_cog, inter_exp, section="logs", days=30)
    payload = json.loads(inter_exp.replies[0]["file"].fp.read().decode("utf-8"))
    stream_entry = payload["logs"]["streams"][0]
    assert stream_entry["channel_name"] is None
    assert stream_entry["display_name"] is None


async def test_edge_30_export_members_sorts_stages_and_computes_accurate_countdowns(e2e_env):
    bot, guild, db, refs = e2e_env
    owner = guild.add_member(1, "owner")
    m_s2 = guild.add_member(11, "s2_user", display_name="Stage2User", roles=[guild.default_role, refs["r_s2"]])
    m_s1 = guild.add_member(12, "s1_user", display_name="Stage1User", roles=[guild.default_role, refs["r_s1"]])
    m_norm = guild.add_member(13, "norm_user", display_name="NormalUser")

    now = datetime.datetime.now(datetime.UTC)
    await db.activity.update_activity(m_s2.id, guild.id)
    await db.activity.set_returned_at(m_s2.id, guild.id, now - datetime.timedelta(days=3))
    await db.activity.update_activity(m_s1.id, guild.id)
    await db.activity.update_activity(m_norm.id, guild.id)
    async with db.pool.acquire() as conn:
        await conn.execute(
            "UPDATE user_activity SET last_active = $1 WHERE user_id = $2",
            (now - datetime.timedelta(days=5)).replace(tzinfo=None),
            m_norm.id,
        )

    cog = ExportCog(bot)
    inter = FakeInteraction(guild, owner)
    await cog.export_data.callback(cog, inter, section="members", days=30)
    payload = json.loads(inter.replies[0]["file"].fp.read().decode("utf-8"))
    members = payload["members"]
    assert [m["stage"] for m in members] == ["stage_2", "stage_1", "normal"]
    assert members[0]["days_remaining_stage_2_grace"] == 4
    assert members[2]["days_until_stage_1"] == 9


# ---------------------------------------------------------------------------
# Feature: Weekly Spotlight (/elites) & Automated Role Synchronization (31 - 34)
# ---------------------------------------------------------------------------


async def test_edge_31_disabling_elite_category_deletes_role_but_keeps_goat_wins(e2e_env, monkeypatch):
    bot, guild, db, refs = e2e_env
    alice = guild.add_member(111, "alice", display_name="Alice")
    r_stream = guild.add_role(6003, "Streamer", position=2)
    await db.elites.upsert_elite_role_states_batch(guild.id, {"streamer": r_stream.id})
    await db.elites.log_elite_wins_batch(
        [(alice.id, guild.id, "streamer", datetime.date(2026, 11, 2 + i * 7)) for i in range(3)]
    )

    monkeypatch.setattr(
        Config,
        "ELITE_ROLES",
        {
            "spotify": {"role_id": guild.add_role(6001, "SpotiViber", position=2).id, "name": "SpotiViber", "color": "0x1DB954"},
            "streamer": {"role_id": 0, "name": "Streamer", "color": "0x9B59B6", "enabled": False},
        },
    )

    cog = ElitesCog(bot)
    await cog.on_ready()

    assert r_stream not in guild.roles
    assert "streamer" not in await db.elites.get_elite_role_state(guild.id)

    ranking = await cog.service.get_hall_of_fame_ranking(guild, limit=10)
    assert ranking[0][0] == alice.id and ranking[0][1].get("streamer") == 3


async def test_edge_32_protected_reaction_role_listed_in_retired_names_is_spared(e2e_env, monkeypatch):
    bot, guild, _db, refs = e2e_env
    r_news = guild.add_role(7500, "NewsPing", position=2)
    r_legacy = guild.add_role(7501, "OldElite", position=2)

    monkeypatch.setattr(
        Config,
        "REACTION_ROLES",
        [{"identifier": "news", "channel_id": refs["general"].id, "mode": "buttons", "mappings": [{"role_id": r_news.id, "label": "News"}]}],
    )
    monkeypatch.setattr(
        Config,
        "ELITE_ROLES",
        {
            "spotify": {"role_id": guild.add_role(6001, "SpotiViber", position=2).id, "name": "SpotiViber", "color": "0x1DB954"},
            "retired_names": ["NewsPing", "OldElite"],
        },
    )

    cog = ElitesCog(bot)
    await cog.on_ready()

    assert r_news in guild.roles
    assert r_legacy not in guild.roles


async def test_edge_33_losing_weekly_category_removes_weekly_role_but_preserves_goat_role(e2e_env, monkeypatch):
    bot, guild, db, _refs = e2e_env
    r_spot = guild.add_role(6001, "SpotiViber", position=2)
    r_goat = guild.add_role(6005, "GOAT", position=2)
    alice = guild.add_member(111, "alice", roles=[guild.default_role, r_spot, r_goat])
    bob = guild.add_member(222, "bob")

    monkeypatch.setattr(
        Config,
        "ELITE_ROLES",
        {
            "spotify": {"role_id": r_spot.id, "name": "SpotiViber", "color": "0x1DB954"},
            "hall_of_fame": {"role_id": r_goat.id, "name": "GOAT", "color": "0xFFD700"},
        },
    )

    prev_mon = datetime.date(2026, 12, 7)
    await db.elites.log_elite_wins_batch([(alice.id, guild.id, "spotify", prev_mon)])
    async with db.pool.acquire() as conn:
        await conn.execute(
            "INSERT INTO daily_stats (user_id, guild_id, channel_id, date, spotify_minutes) VALUES ($1, $2, 0, $3, 180)",
            bob.id,
            guild.id,
            datetime.date(2026, 12, 10),
        )

    monday = datetime.datetime(2026, 12, 14, 0, 15, tzinfo=datetime.UTC)
    cog = ElitesCog(bot)
    await cog.service.run_weekly_elites(guild, now=monday)

    assert r_spot not in alice.roles
    assert r_spot in bob.roles
    assert r_goat in alice.roles


async def test_edge_34_midweek_elites_zero_activity_never_shows_leading_badge(e2e_env, monkeypatch):
    bot, guild, _db, _refs = e2e_env
    alice = guild.add_member(111, "alice")
    wednesday = datetime.datetime(2026, 12, 16, 14, 0, tzinfo=datetime.UTC)
    monkeypatch.setattr("iris.discord.cogs.elites.utc_now", lambda: wednesday)

    cog = ElitesCog(bot)
    inter = FakeInteraction(guild, alice)
    await cog.elites.callback(cog, inter)

    view = inter.replies[0]["view"]
    assert isinstance(view, ModernElitesView)
    texts = [getattr(c, "content", "") for c in _walk_components(view.children) if hasattr(c, "content")]
    assert not any(Messages.WEEKLY_LEADING_TAG in t for t in texts)


# ---------------------------------------------------------------------------
# Feature: Reaction & Button Role Panels (35 - 38)
# ---------------------------------------------------------------------------


async def test_edge_35_switching_panel_from_reactions_to_buttons_edits_in_place(e2e_env, monkeypatch):
    bot, guild, db, refs = e2e_env
    ch = refs["general"]
    role = guild.add_role(7001, "Gamer", position=2)
    existing = await ch.send("old reaction panel")
    await db.reaction_roles.save_reaction_role_message(guild.id, "roles_main", ch.id, existing.id)

    monkeypatch.setattr(
        Config,
        "REACTION_ROLES",
        [
            {
                "identifier": "roles_main",
                "channel_id": ch.id,
                "mode": "buttons",
                "title": "Now Buttons",
                "description": "Click below",
                "mappings": [{"role_id": role.id, "label": "Gamer", "style": "primary"}],
            }
        ],
    )

    cog = ReactionRolesCog(bot)
    await cog.service.init_panels()

    assert len(ch.messages) == 1
    assert len(existing.edited_history) == 1
    buttons = [c for c in _walk_components(existing.view.children) if isinstance(c, discord.ui.Button)]
    assert len(buttons) == 1 and buttons[0].custom_id == f"rr_btn:{role.id}"


async def test_edge_36_missing_custom_emoji_name_warns_without_breaking_panel_or_siblings(e2e_env, monkeypatch, caplog):
    bot, guild, _db, refs = e2e_env
    ch = refs["general"]
    r1 = guild.add_role(7010, "Alpha", position=2)
    r2 = guild.add_role(7011, "Beta", position=2)

    monkeypatch.setattr(
        Config,
        "REACTION_ROLES",
        [
            {
                "identifier": "panel_broken_emoji",
                "channel_id": ch.id,
                "mode": "buttons",
                "mappings": [{"role_id": r1.id, "emoji_name": "ghost_emote", "label": "Alpha"}],
            },
            {
                "identifier": "panel_healthy",
                "channel_id": ch.id,
                "mode": "buttons",
                "mappings": [{"role_id": r2.id, "label": "Beta"}],
            },
        ],
    )

    cog = ReactionRolesCog(bot)
    with caplog.at_level(logging.WARNING, logger="ActivityBot"):
        await cog.service.init_panels()

    assert len(ch.messages) == 2
    assert any("ghost_emote" in r.message for r in caplog.records)


async def test_edge_37_deleted_old_message_during_channel_migration_posts_cleanly_in_new_channel(e2e_env, monkeypatch):
    bot, guild, db, refs = e2e_env
    old_ch = refs["general"]
    new_ch = guild.add_channel(1090, "new-roles")
    role = guild.add_role(7001, "Gamer", position=2)
    await db.reaction_roles.save_reaction_role_message(guild.id, "roles_main", old_ch.id, 999111)

    monkeypatch.setattr(
        Config,
        "REACTION_ROLES",
        [
            {
                "identifier": "roles_main",
                "channel_id": new_ch.id,
                "mode": "buttons",
                "mappings": [{"role_id": role.id, "label": "Gamer"}],
            }
        ],
    )

    cog = ReactionRolesCog(bot)
    await cog.service.init_panels()

    assert len(new_ch.messages) == 1
    assert await db.reaction_roles.get_reaction_role_message(guild.id, "roles_main") == (new_ch.id, new_ch.messages[0].id)


async def test_edge_38_random_reaction_on_buttons_panel_is_ignored_cleanly(e2e_env, monkeypatch):
    bot, guild, _db, refs = e2e_env
    ch = refs["general"]
    alice = guild.add_member(111, "alice")
    role = guild.add_role(7001, "Gamer", position=2)

    monkeypatch.setattr(
        Config,
        "REACTION_ROLES",
        [
            {
                "identifier": "btn_only",
                "channel_id": ch.id,
                "mode": "buttons",
                "mappings": [{"role_id": role.id, "label": "Gamer"}],
            }
        ],
    )

    cog = ReactionRolesCog(bot)
    await cog.service.init_panels()
    panel_msg = ch.messages[0]

    await cog.on_raw_reaction_add(
        SimpleNamespace(guild_id=guild.id, channel_id=ch.id, user_id=alice.id, member=alice, message_id=panel_msg.id, emoji=SimpleNamespace(name="🍕", is_custom_emoji=lambda: False))
    )
    assert role not in alice.roles


# ---------------------------------------------------------------------------
# Feature: Welcome, Leave & Boost Notifications (39 - 41)
# ---------------------------------------------------------------------------


async def test_edge_39_http_404_background_url_still_delivers_png_welcome_card(e2e_env, monkeypatch, caplog):
    bot, guild, _db, refs = e2e_env
    alice = guild.add_member(111, "alice")

    class _FakeResp:
        def __init__(self, status: int):
            self.status = status

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return False

        async def read(self):
            return b""

    class _FakeHttpSession:
        def get(self, _url, **_kwargs):
            return _FakeResp(404)

    bot.http_session = _FakeHttpSession()
    monkeypatch.setattr(Config, "WELCOME", {**Config.WELCOME, "images": ["https://cdn.example.invalid/404.png"]})

    cog = EventsCog(bot)
    with caplog.at_level(logging.WARNING, logger="ActivityBot"):
        await cog.on_member_join(alice)

    assert len(refs["welcome"].messages) == 1
    msg = refs["welcome"].messages[0]
    assert msg.files and msg.files[0].filename == "notification.png"
    assert any("HTTP 404" in r.message for r in caplog.records)


async def test_edge_40_reboosting_after_dedup_window_fires_second_alert_while_nick_edit_does_not(e2e_env, monkeypatch):
    bot, guild, _db, refs = e2e_env
    alice = guild.add_member(111, "alice")
    t_mono = {"now": 1000.0}
    monkeypatch.setattr("iris.discord.cogs.boost.time.monotonic", lambda: t_mono["now"])
    cog = BoostCog(bot)

    before_boost = SimpleNamespace(id=alice.id, bot=False, guild=guild, premium_since=None, display_name="alice", nick=None)
    after_boost = SimpleNamespace(
        id=alice.id,
        bot=False,
        guild=guild,
        premium_since=datetime.datetime(2026, 12, 13, 12, 0, tzinfo=datetime.UTC),
        display_name="alice",
        display_avatar=alice.display_avatar,
        mention=alice.mention,
        name=alice.name,
        nick=None,
    )
    await cog.on_member_update(before_boost, after_boost)
    assert len(refs["boost"].messages) == 1

    # Nickname change keeping identical premium_since does not fire boost alert.
    after_nick = SimpleNamespace(
        id=alice.id,
        bot=False,
        guild=guild,
        premium_since=after_boost.premium_since,
        display_name="AliceNick",
        display_avatar=alice.display_avatar,
        mention=alice.mention,
        name=alice.name,
        nick="AliceNick",
    )
    await cog.on_member_update(after_boost, after_nick)
    assert len(refs["boost"].messages) == 1

    # Re-boosting 20s later (>15s window) fires a second boost alert.
    t_mono["now"] = 1020.0
    after_reboost = SimpleNamespace(
        id=alice.id,
        bot=False,
        guild=guild,
        premium_since=datetime.datetime(2026, 12, 13, 12, 1, tzinfo=datetime.UTC),
        display_name="AliceNick",
        display_avatar=alice.display_avatar,
        mention=alice.mention,
        name=alice.name,
        nick="AliceNick",
    )
    await cog.on_member_update(before_boost, after_reboost)
    assert len(refs["boost"].messages) == 2


async def test_edge_41_malformed_hex_color_in_leave_embed_warns_and_delivers_default_embed(e2e_env, monkeypatch, caplog):
    bot, guild, _db, refs = e2e_env
    alice = guild.add_member(111, "alice")
    monkeypatch.setattr(Config, "LEAVE", {**Config.LEAVE, "color": "not-a-hex"})

    cog = EventsCog(bot)
    with caplog.at_level(logging.WARNING, logger="ActivityBot"):
        await cog.on_member_remove(alice)

    assert len(refs["welcome"].messages) == 1
    assert refs["welcome"].messages[0].embeds[0].color.value == 0x3498DB
    assert any("Invalid hex color" in r.message for r in caplog.records)


# ---------------------------------------------------------------------------
# Feature: Audit Logging & Message Archive (42 - 45)
# ---------------------------------------------------------------------------


async def test_edge_42_sequential_uncached_edits_preserve_incremental_diffs(e2e_env, monkeypatch):
    bot, guild, db, refs = e2e_env
    alice = guild.add_member(111, "alice")
    monkeypatch.setattr(Config, "LOGGING", {**Config.LOGGING, "archive": {"enabled": True, "retention_days": 30}})

    await db.archive.insert_message(
        94201, guild.id, refs["general"].id, alice.id, alice.name, False, "v1", "", datetime.datetime.now(datetime.UTC)
    )
    archive_cog = ArchiveCog(bot)
    bot.cogs["ArchiveCog"] = archive_cog
    log_cog = LoggingCog(bot)

    p1 = SimpleNamespace(channel_id=refs["general"].id, message_id=94201, cached_message=None, data={"content": "v2", "author": {"id": alice.id, "bot": False}})
    p2 = SimpleNamespace(channel_id=refs["general"].id, message_id=94201, cached_message=None, data={"content": "v3", "author": {"id": alice.id, "bot": False}})
    await archive_cog.on_raw_message_edit(p1)
    await log_cog.on_raw_message_edit(p1)
    await archive_cog.on_raw_message_edit(p2)
    await log_cog.on_raw_message_edit(p2)

    assert len(refs["logs"].messages) == 2
    c1 = [item.content for item in _walk_components(refs["logs"].messages[0].view.children) if isinstance(item, discord.ui.TextDisplay)]
    c2 = [item.content for item in _walk_components(refs["logs"].messages[1].view.children) if isinstance(item, discord.ui.TextDisplay)]
    assert not refs["logs"].messages[0].embeds and not refs["logs"].messages[1].embeds
    assert c1[1].endswith("\nv1") and c1[2].endswith("\nv2")
    assert c2[1].endswith("\nv2") and c2[2].endswith("\nv3")


async def test_edge_43_simultaneous_role_name_and_color_logs_once_while_perm_only_skips(e2e_env):
    bot, guild, _db, refs = e2e_env
    mod = guild.add_member(2, "mod")
    role = guild.add_role(4500, "Member", color=0x111111, position=2)
    guild.audit_entries.append(
        SimpleNamespace(action=discord.AuditLogAction.role_update, target=role, user=mod, created_at=datetime.datetime.now(datetime.UTC))
    )

    log_cog = LoggingCog(bot)
    role_updated = SimpleNamespace(
        id=role.id,
        guild=guild,
        name="Citizen",
        mention=role.mention,
        color=discord.Color(0x222222),
        hoist=role.hoist,
        mentionable=role.mentionable,
        permissions=discord.Permissions.none(),
    )
    await log_cog.on_guild_role_update(role, role_updated)
    assert len(refs["logs"].messages) == 1
    assert not refs["logs"].messages[0].embeds
    role_texts = [item.content for item in _walk_components(refs["logs"].messages[0].view.children) if isinstance(item, discord.ui.TextDisplay)]
    # Header + 2 field blocks (name change, color change) + footer = 4 TextDisplay items
    assert len(role_texts) == 4
    assert any("Member" in t and "Citizen" in t for t in role_texts)
    assert any("111111" in t and "222222" in t for t in role_texts)

    # Permission-only change (identical name/color/hoist/mentionable) emits nothing.
    role_perm_only = SimpleNamespace(
        id=role.id,
        guild=guild,
        name="Citizen",
        mention=role.mention,
        color=discord.Color(0x222222),
        hoist=role.hoist,
        mentionable=role.mentionable,
        permissions=discord.Permissions(send_messages=True),
    )
    await log_cog.on_guild_role_update(role_updated, role_perm_only)
    assert len(refs["logs"].messages) == 1


async def test_edge_44_uncached_deleted_attachment_only_message_uses_empty_placeholder(e2e_env, monkeypatch):
    bot, guild, db, refs = e2e_env
    alice = guild.add_member(111, "alice")
    monkeypatch.setattr(Config, "LOGGING", {**Config.LOGGING, "archive": {"enabled": True, "retention_days": 30}})

    await db.archive.insert_message(
        94401, guild.id, refs["general"].id, alice.id, alice.name, False, "", "https://cdn/img.png", datetime.datetime.now(datetime.UTC)
    )
    log_cog = LoggingCog(bot)
    await log_cog.on_raw_message_delete(
        SimpleNamespace(guild_id=guild.id, channel_id=refs["general"].id, message_id=94401, cached_message=None)
    )

    assert len(refs["logs"].messages) == 1
    assert not refs["logs"].messages[0].embeds
    del_texts = [item.content for item in _walk_components(refs["logs"].messages[0].view.children) if isinstance(item, discord.ui.TextDisplay)]
    assert del_texts[1].endswith(f"\n{Messages.LOG_EMPTY_CONTENT}")
    assert del_texts[2].endswith("\nhttps://cdn/img.png")


async def test_edge_45_archive_outage_recovery_preserves_order_and_prune_keeps_sync_state(e2e_env, monkeypatch):
    bot, guild, db, refs = e2e_env
    alice = guild.add_member(111, "alice")
    monkeypatch.setattr(Config, "LOGGING", {**Config.LOGGING, "archive": {"enabled": True, "retention_days": 30}})

    await db.archive.update_sync_state(guild.id, refs["general"].id, 1000, True)
    cog = ArchiveCog(bot)
    await cog.cog_load()
    try:
        for idx in range(1, 5):
            await cog.on_message(
                FakeMessage(94500 + idx, refs["general"], alice, content=f"live {idx}", created_at=datetime.datetime.now(datetime.UTC) - datetime.timedelta(days=45))
            )

        async def boom(_records):
            raise RuntimeError("transient outage")

        monkeypatch.setattr(db.archive, "insert_messages_batch", boom)
        await cog.flush_pending_messages()
        assert len(bot.archive.pending_messages) == 4

        # 5th live message arrives during outage.
        await cog.on_message(FakeMessage(94505, refs["general"], alice, content="live 5"))
        monkeypatch.undo()
        await cog.flush_pending_messages()

        assert [r[0] for r in bot.archive.pending_messages] == []
        for mid in range(94501, 94506):
            assert await db.archive.get_message(mid) is not None

        deleted = await db.archive.prune_database(retention_days=30)
        assert deleted == 4
        assert await db.archive.get_message(94505) is not None
        states = await db.archive.get_sync_states_for_guild(guild.id)
        assert states[refs["general"].id]["is_completed"] is True
    finally:
        await cog.cog_unload()
