"""E2E Scenarios 40-47: Reaction/Button Role Panels, Permissions, /export, /sync, and Analytics."""

import json
from types import SimpleNamespace

import discord

from iris.config import Config
from iris.discord.cogs.admin import AdminCog
from iris.discord.cogs.presence import PresenceCog
from iris.discord.cogs.reaction_roles import ReactionRolesCog
from iris.discord.cogs.reports import ReportsCog
from tests.e2e.fakes import FakeInteraction


async def test_scenario_40_reaction_role_panels_edit_existing_or_recreate_missing(e2e_env, monkeypatch):
    bot, guild, db, refs = e2e_env
    r_gamer = guild.add_role(7001, "Gamer", position=2)
    ch = refs["general"]

    existing_msg = await ch.send("old panel text")
    await db.reaction_roles.save_reaction_role_message(guild.id, "panel_existing", ch.id, existing_msg.id)
    await db.reaction_roles.save_reaction_role_message(guild.id, "panel_deleted", ch.id, 999999)

    monkeypatch.setattr(
        Config,
        "REACTION_ROLES",
        [
            {
                "identifier": "panel_existing",
                "mode": "buttons",
                "channel_id": ch.id,
                "title": "Roles",
                "description": "Pick",
                "mappings": [{"role_id": r_gamer.id, "label": "Gamer", "style": "primary"}],
            },
            {
                "identifier": "panel_deleted",
                "mode": "buttons",
                "channel_id": ch.id,
                "title": "Roles 2",
                "description": "Pick 2",
                "mappings": [{"role_id": r_gamer.id, "label": "Gamer", "style": "primary"}],
            },
        ],
    )

    cog = ReactionRolesCog(bot)
    await cog.init_reaction_roles()

    # Existing panel was edited in place rather than reposted.
    assert len(existing_msg.edited_history) == 1
    new_panel_loc = await db.reaction_roles.get_reaction_role_message(guild.id, "panel_deleted")
    assert new_panel_loc is not None and new_panel_loc[1] != 999999

    # Running init again with unchanged config must be a no-op (0 redundant API edits!).
    await cog.init_reaction_roles()
    assert len(existing_msg.edited_history) == 1


async def test_scenario_41_persistent_button_toggles_role_on_and_off(e2e_env):
    bot, guild, db, refs = e2e_env
    r_gamer = guild.add_role(7001, "Gamer", position=2)
    alice = guild.add_member(111, "alice")

    cog = ReactionRolesCog(bot)
    inter1 = FakeInteraction(
        guild, alice, interaction_type=discord.InteractionType.component, data={"custom_id": f"rr_btn:{r_gamer.id}"}
    )
    await cog.on_interaction(inter1)
    assert r_gamer in alice.roles and inter1.replies[0]["ephemeral"] is True

    inter2 = FakeInteraction(
        guild, alice, interaction_type=discord.InteractionType.component, data={"custom_id": f"rr_btn:{r_gamer.id}"}
    )
    await cog.on_interaction(inter2)
    assert r_gamer not in alice.roles and inter2.replies[0]["ephemeral"] is True


async def test_scenario_42_higher_role_triggers_hierarchy_error_cleanly(e2e_env, monkeypatch):
    bot, guild, db, refs = e2e_env
    r_vip = guild.add_role(7099, "VIP", position=99)  # Higher than bot top role (position 50)
    alice = guild.add_member(111, "alice")
    ch = refs["general"]
    panel_msg = await ch.send("react panel")

    monkeypatch.setattr(
        Config,
        "REACTION_ROLES",
        [
            {
                "identifier": "legacy_react",
                "mode": "reactions",
                "channel_id": ch.id,
                "mappings": [{"role_id": r_vip.id, "emoji": "⭐"}],
            }
        ],
    )
    await db.reaction_roles.save_reaction_role_message(guild.id, "legacy_react", ch.id, panel_msg.id)

    cog = ReactionRolesCog(bot)
    await cog.init_reaction_roles()
    # Button click above hierarchy responds with error instead of failing interaction.
    inter = FakeInteraction(
        guild, alice, interaction_type=discord.InteractionType.component, data={"custom_id": f"rr_btn:{r_vip.id}"}
    )
    await cog.on_interaction(inter)
    assert r_vip not in alice.roles
    assert len(inter.replies) == 1 and inter.replies[0]["ephemeral"] is True

    # Reaction on legacy panel catches Forbidden gracefully.
    await cog.on_raw_reaction_add(
        SimpleNamespace(
            guild_id=guild.id,
            channel_id=ch.id,
            user_id=alice.id,
            member=alice,
            message_id=panel_msg.id,
            emoji=SimpleNamespace(is_custom_emoji=lambda: False, name="⭐"),
        )
    )
    assert r_vip not in alice.roles


async def test_scenario_43_guild_admin_non_owner_blocked_by_owner_check(e2e_env):
    bot, guild, db, refs = e2e_env
    admin_role = guild.add_role(8001, "GuildAdmin", position=10, permissions=discord.Permissions(administrator=True))
    bob = guild.add_member(222, "bob_admin", roles=[guild.default_role, admin_role])
    owner = guild.add_member(1, "real_owner")

    cog = ReportsCog(bot)
    owner_check = cog.export_data.checks[0]
    assert await owner_check(SimpleNamespace(client=bot, user=bob, guild=guild)) is False
    assert await owner_check(SimpleNamespace(client=bot, user=owner, guild=guild)) is True


async def test_scenario_44_export_section_filter_skips_unrelated_queries(e2e_env, monkeypatch):
    bot, guild, db, refs = e2e_env
    owner = guild.add_member(1, "owner")

    calls = {"activity": 0, "voice": 0}
    orig_act = db.activity.get_guild_export_users

    async def spy_act(*a, **kw):
        calls["activity"] += 1
        return await orig_act(*a, **kw)

    monkeypatch.setattr(db.activity, "get_guild_export_users", spy_act)

    cog = ReportsCog(bot)
    inter = FakeInteraction(guild, owner)
    await cog.export_data.callback(cog, inter, section="server", days=30)

    assert calls["activity"] == 0
    payload = json.loads(inter.replies[0]["file"].fp.read().decode("utf-8"))
    assert set(payload.keys()) == {"meta", "server"}
    assert len(payload["server"]["roles"]) > 0
    assert len(payload["server"]["channels"]) > 0


async def test_scenario_45_full_export_produces_complete_valid_json_and_summary(e2e_env):
    bot, guild, db, refs = e2e_env
    owner = guild.add_member(1, "owner")
    alice = guild.add_member(111, "alice", roles=[guild.default_role, refs["r_s1"]])

    now = Config.BOT_STARTED_AT if hasattr(Config, "BOT_STARTED_AT") else None
    del now
    await db.activity.record_message_activity(alice.id, guild.id, refs["general"].id, points=25.0)
    await db.games.add_game_minutes(alice.id, guild.id, "WoW", 40.0)
    await db.history.log_membership_event(alice.id, guild.id, "JOIN")
    await db.history.log_role(alice.id, guild.id, "WoW", "ADDED")

    cog = ReportsCog(bot)
    inter = FakeInteraction(guild, owner)
    await cog.export_data.callback(cog, inter, section="all", days=30)

    reply = inter.replies[0]
    assert reply["ephemeral"] is True and reply["embed"] is not None
    assert len(reply["embed"].fields) == 4
    parsed = json.loads(reply["file"].fp.read().decode("utf-8"))
    assert parsed["meta"]["schema_version"] == 1
    assert parsed["members"][0]["stage"] == "stage_1"
    assert parsed["games"]["popularity_alltime"][0]["top_players"][0]["user_id"] == alice.id


async def test_scenario_46_prefix_sync_and_clear_enforce_admin_channel(e2e_env):
    bot, guild, db, refs = e2e_env
    owner = guild.add_member(1, "owner")
    cog = AdminCog(bot)

    async def _send_general(msg):
        return await refs["general"].send(msg)

    async def _send_admin(msg):
        return await refs["admin"].send(msg)

    ctx_wrong = SimpleNamespace(author=owner, guild=guild, channel=refs["general"], send=_send_general)
    await cog.clear_commands_prefix.callback(cog, ctx_wrong)
    assert len(bot.tree.cleared_calls) == 0
    assert len(refs["general"].messages) == 1

    ctx_ok = SimpleNamespace(author=owner, guild=guild, channel=refs["admin"], send=_send_admin)
    await cog.clear_commands_prefix.callback(cog, ctx_ok)
    assert len(bot.tree.cleared_calls) == 2
    await cog.sync_prefix.callback(cog, ctx_ok, "guild")
    assert guild.id in bot.tree.synced_calls


async def test_scenario_47_peak_heatmap_and_presence_transient_db_error_recovery(e2e_env, monkeypatch):
    bot, guild, db, refs = e2e_env
    alice = guild.add_member(111, "alice")

    import datetime
    now = datetime.datetime.now(datetime.timezone.utc)
    await db.archive.insert_message(1, guild.id, refs["general"].id, alice.id, alice.name, False, "hi", "", now)

    reports_cog = ReportsCog(bot)
    inter = FakeInteraction(guild, alice)
    await reports_cog.server_analysis.callback(reports_cog, inter, type="peak", timeframe="30")
    assert inter.replies[0]["file"].filename == "peak_heatmap.png"

    # Simulate transient DB error on PresenceCog "games" cycle -> must not crash loop!
    monkeypatch.setattr(Config, "PRESENCE_ROTATION", ["games"])
    pres_cog = PresenceCog(bot)

    async def failing_stats(*args, **kwargs):
        raise RuntimeError("Transient Postgres timeout")

    monkeypatch.setattr(db.games, "get_game_stats_report", failing_stats)
    await pres_cog.presence_task.coro(pres_cog)  # Should catch & log, not raise.

    # Next cycle with healthy DB recovers normally (falls back to sassy when stats empty).
    async def empty_stats(*args, **kwargs):
        return []

    monkeypatch.setattr(db.games, "get_game_stats_report", empty_stats)
    await pres_cog.presence_task.coro(pres_cog)
    assert len(bot.presence_history) == 1
