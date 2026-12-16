"""E2E Wave 3 Scenarios 135-142: Audit Degradation, Archive Cursors/Retention, Admin Sync, Export & Presence."""

import asyncio
import datetime
import inspect
import json
from types import SimpleNamespace

import discord

from iris.config import Config
from iris.discord.cogs.admin import AdminCog
from iris.discord.cogs.analytics import AnalyticsCog
from iris.discord.cogs.archive import ArchiveCog
from iris.discord.cogs.export import ExportCog
from iris.discord.cogs.logging import LoggingCog
from iris.discord.cogs.presence import PresenceCog
from tests.e2e.fakes import FakeInteraction, FakeMessage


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


async def test_scenario_135_missing_view_audit_log_permission_still_logs_role_and_channel_events(e2e_env):
    bot, guild, db, refs = e2e_env
    # Strip view_audit_log from bot role.
    refs["r_bot_top"].permissions = discord.Permissions(send_messages=True, embed_links=True, manage_roles=True)
    new_role = guild.add_role(5060, "ModRole", position=2)
    temp_chan = guild.add_channel(1060, "ephemeral-chat")

    now = datetime.datetime.now(datetime.UTC)
    mod_x = guild.add_member(777, "mod_x")
    guild.audit_entries.append(
        SimpleNamespace(action=discord.AuditLogAction.role_create, target=SimpleNamespace(id=new_role.id), user=mod_x, created_at=now)
    )

    cog = LoggingCog(bot)
    await cog.on_guild_role_create(new_role)
    await cog.on_guild_channel_delete(temp_chan)

    assert len(refs["logs"].messages) == 2
    first_card_header = _log_card_texts(refs["logs"].messages[0])[0]
    assert "-# @" not in first_card_header
    assert isinstance(refs["logs"].messages[0].view.children[0].children[0], discord.ui.TextDisplay)
    assert "ephemeral-chat" in _log_card_texts(refs["logs"].messages[1])[0]


async def test_scenario_136_archive_disabled_skips_uncached_delete_and_log_self_filters_bot_msg(e2e_env, monkeypatch):
    bot, guild, db, refs = e2e_env
    alice = guild.add_member(111, "alice")
    now = datetime.datetime.now(datetime.UTC)
    await db.archive.insert_message(9701, guild.id, refs["general"].id, alice.id, alice.name, False, "secret", "", now)
    await db.archive.insert_message(9702, guild.id, refs["general"].id, bot.user.id, bot.user.name, True, "bot msg", "", now)

    cog = LoggingCog(bot)

    monkeypatch.setitem(Config.LOGGING["archive"], "enabled", False)
    await cog.on_raw_message_delete(
        SimpleNamespace(guild_id=guild.id, channel_id=refs["general"].id, message_id=9701, cached_message=None)
    )
    assert len(refs["logs"].messages) == 0

    monkeypatch.setitem(Config.LOGGING["archive"], "enabled", True)
    monkeypatch.setitem(Config.LOGGING, "log_self", False)
    await cog.on_raw_message_delete(
        SimpleNamespace(guild_id=guild.id, channel_id=refs["general"].id, message_id=9702, cached_message=None)
    )
    assert len(refs["logs"].messages) == 0


async def test_scenario_137_historical_sync_paginates_cursor_until_empty_marks_completed(e2e_env, monkeypatch):
    bot, guild, db, refs = e2e_env
    alice = guild.add_member(111, "alice")

    # Mark all other text channels completed so loop focuses strictly on refs["general"].
    for ch in guild.text_channels:
        if ch.id != refs["general"].id:
            await db.archive.update_sync_state(guild.id, ch.id, None, True)

    base = datetime.datetime(2026, 12, 1, 12, 0, tzinfo=datetime.UTC)
    for i in range(1, 6):
        refs["general"].messages.append(
            FakeMessage(1000 + i, refs["general"], alice, content=f"msg {i}", created_at=base + datetime.timedelta(minutes=i))
        )

    monkeypatch.setitem(Config.LOGGING["archive"], "historical_sync", {"enabled": True, "delay_seconds": 1, "batch_size": 2})

    cog = ArchiveCog(bot)
    # 5 msgs with batch_size=2 -> 3 data ticks (2+2+1) + 1 empty tick to mark completed.
    for _ in range(4):
        await cog.historical_sync_loop.coro(cog)

    states = await db.archive.get_sync_states_for_guild(guild.id)
    assert states[refs["general"].id]["is_completed"] is True
    for mid in range(1001, 1006):
        assert (await db.archive.get_message(mid)) is not None


async def test_scenario_138_archive_prune_respects_retention_zero_vs_positive_days(e2e_env, monkeypatch):
    bot, guild, db, refs = e2e_env
    alice = guild.add_member(111, "alice")
    now = datetime.datetime.now(datetime.UTC)
    old_ts = now - datetime.timedelta(days=400)
    recent_ts = now - datetime.timedelta(days=5)

    await db.archive.insert_message(9801, guild.id, refs["general"].id, alice.id, alice.name, False, "ancient", "", old_ts)
    await db.archive.insert_message(9802, guild.id, refs["general"].id, alice.id, alice.name, False, "recent", "", recent_ts)

    cog = ArchiveCog(bot)

    monkeypatch.setitem(Config.LOGGING["archive"], "retention_days", 0)
    await cog.prune_archive_loop.coro(cog)
    assert await db.archive.get_message(9801) is not None
    assert await db.archive.get_message(9802) is not None

    monkeypatch.setitem(Config.LOGGING["archive"], "retention_days", 30)
    await cog.prune_archive_loop.coro(cog)
    assert await db.archive.get_message(9801) is None
    assert await db.archive.get_message(9802) is not None


async def test_scenario_139_sync_modes_and_owner_slash_permissions(e2e_env):
    bot, guild, db, refs = e2e_env
    guild_owner = guild.add_member(guild.owner_id, "server_owner")
    bot_owner = guild.add_member(777, "app_owner")
    bot.owner_ids = {bot_owner.id}
    r_admin = guild.add_role(5090, "Admin", position=2, permissions=discord.Permissions(administrator=True))
    plain_admin = guild.add_member(888, "plain_admin", roles=[guild.default_role, r_admin])

    cog = AdminCog(bot)

    async def _passes_checks(checks, target):
        for chk in checks:
            res = chk(target)
            if inspect.isawaitable(res):
                res = await res
            if not res:
                return False
        return True

    def _slash_inter(user):
        inter = FakeInteraction(guild, user)
        inter.client = bot
        return inter

    # Plain admin fails is_owner_slash check while guild_owner and bot_owner both pass.
    checks = cog.sync_slash.checks
    assert await _passes_checks(checks, _slash_inter(guild_owner))
    assert await _passes_checks(checks, _slash_inter(bot_owner))
    assert not await _passes_checks(checks, _slash_inter(plain_admin))

    inter_copy = FakeInteraction(guild, bot_owner)
    await cog.sync_slash.callback(cog, inter_copy, mode="copy")
    inter_global = FakeInteraction(guild, guild_owner)
    await cog.sync_slash.callback(cog, inter_global, mode="global")

    assert guild.id in bot.tree.copied_calls
    assert guild.id in bot.tree.synced_calls
    assert None in bot.tree.synced_calls


async def test_scenario_140_prefix_sync_modes_and_owner_prefix_check(e2e_env):
    bot, guild, db, refs = e2e_env
    owner = guild.add_member(guild.owner_id, "owner")
    r_admin = guild.add_role(5091, "Admin", position=2, permissions=discord.Permissions(administrator=True))
    plain_admin = guild.add_member(888, "plain_admin", roles=[guild.default_role, r_admin])
    cog = AdminCog(bot)

    async def _send_admin(msg):
        return await refs["admin"].send(msg)

    async def _passes_prefix_checks(target):
        for chk in cog.sync_prefix.checks:
            res = chk(target)
            if inspect.isawaitable(res):
                res = await res
            if not res:
                return False
        return True

    # is_owner_prefix blocks plain administrator while allowing guild owner.
    owner_ctx = SimpleNamespace(bot=bot, author=owner, guild=guild, channel=refs["admin"], send=_send_admin)
    admin_ctx = SimpleNamespace(bot=bot, author=plain_admin, guild=guild, channel=refs["admin"], send=_send_admin)
    assert await _passes_prefix_checks(owner_ctx)
    assert not await _passes_prefix_checks(admin_ctx)

    await cog.sync_prefix.callback(cog, owner_ctx, "copy")
    await cog.sync_prefix.callback(cog, owner_ctx, "global")
    assert guild.id in bot.tree.copied_calls
    assert guild.id in bot.tree.synced_calls
    assert None in bot.tree.synced_calls


async def test_scenario_141_export_server_section_maps_explicit_text_and_voice_overwrites(e2e_env):
    bot, guild, db, refs = e2e_env
    owner = guild.add_member(guild.owner_id, "owner")
    r_vip = guild.add_role(5071, "VIP", position=2)
    r_dj = guild.add_role(5072, "DJ", position=2)

    vip_chan = guild.add_channel(1071, "vip-lounge")
    vip_chan.overwrites[guild.default_role] = discord.PermissionOverwrite(view_channel=False)
    vip_chan.overwrites[r_vip] = discord.PermissionOverwrite(view_channel=True)
    refs["voice1"].overwrites[r_dj] = discord.PermissionOverwrite(connect=True)

    cog = ExportCog(bot)
    inter = FakeInteraction(guild, owner)
    await cog.export_data.callback(cog, inter, section="server")

    payload = json.loads(inter.replies[0]["file"].fp.getvalue().decode("utf-8"))
    roles_by_name = {r["name"]: r for r in payload["server"]["roles"]}
    channels_by_name = {c["name"]: c for c in payload["server"]["channels"]}

    assert "#vip-lounge" in roles_by_name["VIP"]["explicit_channel_access"]
    assert f"#{refs['voice1'].name}" in roles_by_name["DJ"]["explicit_channel_access"]
    assert channels_by_name["vip-lounge"]["visibility"] == "private"
    assert any(r["id"] == r_vip.id for r in channels_by_name["vip-lounge"]["allowed_roles"])


async def test_scenario_142_presence_cog_rotates_all_categories_and_falls_back_on_empty_db(e2e_env, monkeypatch):
    bot, guild, db, refs = e2e_env
    alice = guild.add_member(111, "alice", display_name="AliceElite")
    monkeypatch.setattr(Config, "PRESENCE_ROTATION", ["stats", "elites", "games", "sassy"])

    cog = PresenceCog(bot)
    # Ticks 1-4: empty DB -> elites and games gracefully fall back to sassy.
    for _ in range(4):
        await cog.presence_task.coro(cog)
    assert len(bot.presence_history) == 4

    # Populate elite & monthly game stats, then run elites & games ticks.
    await db.elites.log_elite_wins_batch([(alice.id, guild.id, "spotify", datetime.date(2026, 12, 7))])
    await db.games.add_game_minutes(alice.id, guild.id, "WoW", 120.0)

    cog.current_index = 1  # elites tick, then games tick
    await cog.presence_task.coro(cog)
    await cog.presence_task.coro(cog)

    assert len(bot.presence_history) == 6
    assert "AliceElite" in bot.presence_history[4].name
    assert "WoW" in bot.presence_history[5].name


async def test_archive_cog_updates_edits_independently_and_coordinates_with_logging(e2e_env, monkeypatch):
    bot, guild, db, refs = e2e_env
    alice = guild.add_member(111, "alice")
    await db.archive.insert_message(
        9910, guild.id, refs["general"].id, alice.id, alice.name, False, "v1", "", datetime.datetime.now(datetime.UTC)
    )

    archive_cog = ArchiveCog(bot)
    bot.cogs["ArchiveCog"] = archive_cog
    log_cog = LoggingCog(bot)

    # Even with message_edit audit logging disabled, ArchiveCog persists edits to the archive DB.
    monkeypatch.setitem(Config.LOGGING["events"], "message_edit", {"enabled": False, "channel_id": None})
    p1 = SimpleNamespace(
        guild_id=guild.id,
        channel_id=refs["general"].id,
        message_id=9910,
        cached_message=None,
        data={"content": "v2", "author": {"id": str(alice.id), "bot": False}},
    )
    await archive_cog.on_raw_message_edit(p1)
    stored = await db.archive.get_message(9910)
    assert stored is not None and stored["content"] == "v2"
    assert len(refs["logs"].messages) == 0

    # Concurrent dispatch of ArchiveCog + LoggingCog preserves the exact pre-edit diff without DB race.
    monkeypatch.setitem(Config.LOGGING["events"], "message_edit", {"enabled": True, "channel_id": None})
    p2 = SimpleNamespace(
        guild_id=guild.id,
        channel_id=refs["general"].id,
        message_id=9910,
        cached_message=None,
        data={"content": "v3", "author": {"id": str(alice.id), "bot": False}},
    )
    await asyncio.gather(archive_cog.on_raw_message_edit(p2), log_cog.on_raw_message_edit(p2))
    stored2 = await db.archive.get_message(9910)
    assert stored2 is not None and stored2["content"] == "v3"
    assert len(refs["logs"].messages) == 1
    texts = _log_card_texts(refs["logs"].messages[0])
    assert any("v2" in t for t in texts[1:-1]) and any("v3" in t for t in texts[1:-1])


async def test_analytics_service_invalidates_cache_on_activity_epoch_bump(e2e_env, monkeypatch):
    bot, guild, db, refs = e2e_env
    alice = guild.add_member(111, "alice")
    now = datetime.datetime.now(datetime.UTC)
    await db.voice.start_voice_session(alice.id, guild.id, refs["voice1"].id, now - datetime.timedelta(minutes=10), 2.0, False, None)
    await db.voice.finalize_voice_session_tx(alice.id, guild.id, refs["voice1"].id, now, 2.0, False, None, True)

    calls = {"count": 0}
    orig = db.analytics.get_voice_usage_raw

    async def spy_voice(*args, **kwargs):
        calls["count"] += 1
        return await orig(*args, **kwargs)

    monkeypatch.setattr(db.analytics, "get_voice_usage_raw", spy_voice)
    cog = AnalyticsCog(bot)

    await cog.service.get_analysis_chart(guild, "voice", "30")
    await cog.service.get_analysis_chart(guild, "voice", "30")
    assert calls["count"] == 1

    # New voice session bumps activity epoch -> next analysis query refreshes cache.
    await db.voice.start_voice_session(alice.id, guild.id, refs["voice1"].id, now - datetime.timedelta(minutes=5), 2.0, False, None)
    await db.voice.finalize_voice_session_tx(alice.id, guild.id, refs["voice1"].id, now, 2.0, False, None, True)
    await cog.service.get_analysis_chart(guild, "voice", "30")
    assert calls["count"] == 2
