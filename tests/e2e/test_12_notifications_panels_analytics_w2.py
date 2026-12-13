"""E2E Scenarios 83-89: Embed Notifications, Channel Migration, Multi-Row Role Panels, Bar Charts, and Departed Exports."""

import datetime
import json
from types import SimpleNamespace

import discord

from iris.config import Config
from iris.discord.cogs.admin import AdminCog
from iris.discord.cogs.analytics import AnalyticsCog
from iris.discord.cogs.events import EventsCog
from iris.discord.cogs.export import ExportCog
from iris.discord.cogs.reaction_roles import ReactionRolesCog
from tests.e2e.fakes import FakeInteraction


async def test_scenario_83_member_leave_embed_mode_interpolates_without_pillow(e2e_env, monkeypatch):
    bot, guild, db, refs = e2e_env
    dan = guild.add_member(444, "dan", display_name="Dan")

    async def fail_if_pillow_called(*args, **kwargs):
        raise AssertionError("Pillow should not be called in embed mode")

    monkeypatch.setattr("iris.services.notifications.get_welcome_card", fail_if_pillow_called)

    cog = EventsCog(bot)
    await cog.on_member_remove(dan)

    assert len(refs["welcome"].messages) == 1
    msg = refs["welcome"].messages[0]
    assert len(msg.embeds) == 1 and "dan" in msg.embeds[0].description


async def test_scenario_84_missing_notification_channel_returns_cleanly(e2e_env, monkeypatch):
    bot, guild, db, refs = e2e_env
    dan = guild.add_member(444, "dan")
    monkeypatch.setattr(Config, "WELCOME", {**Config.WELCOME, "channel_id": 9999999})

    cog = EventsCog(bot)
    await cog.on_member_join(dan)  # Must not raise!


async def test_scenario_85_reaction_role_panel_channel_migration_cleans_old_and_saves_new(e2e_env, monkeypatch):
    bot, guild, db, refs = e2e_env
    r_gamer = guild.add_role(7001, "Gamer", position=2)
    old_ch = refs["general"]
    new_ch = guild.add_channel(1088, "roles")

    old_msg = await old_ch.send("old roles panel")
    await db.reaction_roles.save_reaction_role_message(guild.id, "roles_main", old_ch.id, old_msg.id)

    monkeypatch.setattr(
        Config,
        "REACTION_ROLES",
        [
            {
                "identifier": "roles_main",
                "mode": "buttons",
                "channel_id": new_ch.id,
                "title": "Roles",
                "description": "Migrated",
                "mappings": [{"role_id": r_gamer.id, "label": "Gamer", "style": "primary"}],
            }
        ],
    )

    cog = ReactionRolesCog(bot)
    await cog.init_reaction_roles()

    assert old_msg not in old_ch.messages
    assert len(new_ch.messages) == 1
    saved = await db.reaction_roles.get_reaction_role_message(guild.id, "roles_main")
    assert saved == (new_ch.id, new_ch.messages[0].id)


async def test_scenario_86_disabled_panel_skipped_and_7_buttons_split_across_2_rows(e2e_env, monkeypatch):
    bot, guild, db, refs = e2e_env
    ch = refs["general"]
    roles = [guild.add_role(7100 + i, f"Role{i}", position=2) for i in range(7)]

    monkeypatch.setattr(
        Config,
        "REACTION_ROLES",
        [
            {
                "identifier": "disabled_panel",
                "enabled": False,
                "mode": "buttons",
                "channel_id": ch.id,
                "mappings": [{"role_id": roles[0].id, "label": "Off"}],
            },
            {
                "identifier": "multi_row_panel",
                "enabled": True,
                "mode": "buttons",
                "row_size": 5,
                "channel_id": ch.id,
                "title": "7 Roles",
                "description": "Pick",
                "mappings": [{"role_id": r.id, "label": r.name} for r in roles],
            },
        ],
    )

    cog = ReactionRolesCog(bot)
    await cog.init_reaction_roles()

    assert len(ch.messages) == 1
    view = ch.messages[0].view
    container = view.children[0]
    rows = [c for c in container.children if isinstance(c, discord.ui.ActionRow)]
    assert len(rows) == 2
    assert len(rows[0].children) == 5
    assert len(rows[1].children) == 2


async def test_scenario_87_unmapped_reaction_ignored_and_mapped_removal_strips_role(e2e_env, monkeypatch):
    bot, guild, db, refs = e2e_env
    r_gamer = guild.add_role(7001, "Gamer", position=2)
    alice = guild.add_member(111, "alice", roles=[guild.default_role, r_gamer])
    ch = refs["general"]
    panel_msg = await ch.send("react panel")
    await db.reaction_roles.save_reaction_role_message(guild.id, "react_panel", ch.id, panel_msg.id)

    monkeypatch.setattr(
        Config,
        "REACTION_ROLES",
        [
            {
                "identifier": "react_panel",
                "mode": "reactions",
                "channel_id": ch.id,
                "mappings": [{"role_id": r_gamer.id, "emoji": "🎮"}],
            }
        ],
    )

    cog = ReactionRolesCog(bot)
    await cog.init_reaction_roles()

    # Unmapped pizza reaction -> nothing changes.
    await cog.on_raw_reaction_add(
        SimpleNamespace(
            guild_id=guild.id,
            channel_id=ch.id,
            user_id=alice.id,
            member=alice,
            message_id=panel_msg.id,
            emoji=SimpleNamespace(is_custom_emoji=lambda: False, name="🍕"),
        )
    )
    assert r_gamer in alice.roles

    # Mapped game reaction removed -> role stripped.
    await cog.on_raw_reaction_remove(
        SimpleNamespace(
            guild_id=guild.id,
            channel_id=ch.id,
            user_id=alice.id,
            member=None,
            message_id=panel_msg.id,
            emoji=SimpleNamespace(is_custom_emoji=lambda: False, name="🎮"),
        )
    )
    assert r_gamer not in alice.roles


async def test_scenario_88_server_analysis_bar_charts_and_empty_period_notice(e2e_env):
    bot, guild, db, refs = e2e_env
    alice = guild.add_member(111, "alice")

    cog = AnalyticsCog(bot)
    # Empty period notice first
    inter_empty = FakeInteraction(guild, alice)
    await cog.server_analysis.callback(cog, inter_empty, type="voice", timeframe="7")
    assert inter_empty.replies[0]["content"] is not None

    # Populate messages and voice sessions, then render all 3 bar chart modes!
    now = datetime.datetime.now(datetime.UTC)
    await db.archive.insert_message(1, guild.id, refs["general"].id, alice.id, alice.name, False, "hello", "", now)
    await db.voice.start_voice_session(alice.id, guild.id, refs["voice1"].id, now - datetime.timedelta(minutes=20), 2.0, False, None)
    await db.voice.finalize_voice_session_tx(alice.id, guild.id, refs["voice1"].id, now, 2.0, False, None, True)

    for chart_type, fname in [("voice", "voice_bars.png"), ("dedication", "dedication_bars.png"), ("text_channels", "channel_bars.png")]:
        inter = FakeInteraction(guild, alice)
        await cog.server_analysis.callback(cog, inter, type=chart_type, timeframe="30")
        assert inter.replies[0]["file"] is not None
        assert inter.replies[0]["file"].filename == fname


async def test_scenario_89_export_games_handles_departed_players_and_sync_copy(e2e_env):
    bot, guild, db, refs = e2e_env
    owner = guild.add_member(1, "owner")
    # Departed user ID 88888 (not in guild.members) has game playtime!
    await db.games.add_game_minutes(88888, guild.id, "WoW", 120.0)

    export_cog = ExportCog(bot)
    inter_exp = FakeInteraction(guild, owner)
    await export_cog.export_data.callback(export_cog, inter_exp, section="games", days=30)

    parsed = json.loads(inter_exp.replies[0]["file"].fp.read().decode("utf-8"))
    top_player = parsed["games"]["popularity_alltime"][0]["top_players"][0]
    assert top_player["user_id"] == 88888
    assert top_player["display_name"] is None

    admin_cog = AdminCog(bot)
    inter_sync = FakeInteraction(guild, owner)
    await admin_cog.sync_slash.callback(admin_cog, inter_sync, mode="copy")
    assert guild.id in bot.tree.copied_calls
    assert guild.id in bot.tree.synced_calls

