"""Wave 10 Adversarial E2E Scenarios (39 - 54): Panels, Logging, Archive & Admin Ops."""

import asyncio
import datetime
import json
import shutil
from types import SimpleNamespace

import asyncpg
import discord
import pytest

from iris.bot import IrisBot
from iris.config import Config, Messages
from iris.config.validation import validate_config
from iris.discord.cogs.admin import AdminCog
from iris.discord.cogs.archive import ArchiveCog
from iris.discord.cogs.events import EventsCog
from iris.discord.cogs.export import ExportCog
from iris.discord.cogs.logging import LoggingCog
from iris.discord.cogs.reaction_roles import ReactionRolesCog
from iris.discord.role_provisioning import sync_elite_roles
from iris.services.archive_sync import HistoricalArchiveSync
from iris.ui.icons import Icons
from tests.e2e.fakes import FakeGuild, FakeInteraction, FakeMessage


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
    texts: list[str] = []
    for item in _walk_components(msg.view.children):
        if isinstance(item, discord.ui.TextDisplay):
            texts.append(item.content)
    return texts


def _make_fake_bot_for_errors(bot):
    class _ErrorHarness:
        _on_app_command_error = IrisBot._on_app_command_error

    return _ErrorHarness()


# ---------------------------------------------------------------------------
# Feature 9: Reaction roles and persistent button panels (39 - 42)
# ---------------------------------------------------------------------------


async def test_w10_39_reacting_with_buttons_emoji_on_buttons_panel_ignored(e2e_env, monkeypatch):
    bot, guild, db, refs = e2e_env
    alice = guild.add_member(111, "alice")
    r_gamer = guild.add_role(3301, "Gamer", position=2)

    monkeypatch.setattr(Config, "REACTION_ROLES", [{
        "identifier": "roles_btn",
        "enabled": True,
        "channel_id": refs["general"].id,
        "mode": "buttons",
        "title": "Pick Roles",
        "description": "Click buttons",
        "mappings": [{"role_id": r_gamer.id, "label": "Gamer", "emoji": "🔔"}],
    }])

    cog = ReactionRolesCog(bot)
    await cog.service.init_panels()
    panel_msg = refs["general"].messages[-1]

    # Alice clicks the button -> gets Gamer role
    inter = FakeInteraction(
        guild, alice, refs["general"],
        interaction_type=discord.InteractionType.component,
        data={"custom_id": f"rr_btn:{r_gamer.id}"},
    )
    await cog.on_interaction(inter)
    assert r_gamer in alice.roles

    # Alice adds and removes the same 🔔 reaction on the buttons-mode panel
    await cog._handle_reaction(
        SimpleNamespace(guild_id=guild.id, channel_id=refs["general"].id, message_id=panel_msg.id, user_id=alice.id, member=alice, emoji=discord.PartialEmoji(name="🔔")),
        add_role=True,
    )
    await cog._handle_reaction(
        SimpleNamespace(guild_id=guild.id, channel_id=refs["general"].id, message_id=panel_msg.id, user_id=alice.id, member=alice, emoji=discord.PartialEmoji(name="🔔")),
        add_role=False,
    )

    assert r_gamer in alice.roles, (
        "Reaction events on a mode='buttons' panel hijacked and removed the button-granted role"
    )


async def test_w10_40_unresolvable_button_emoji_without_label_or_duplicate_role_fails_validation(e2e_env, tmp_path, monkeypatch):
    bot, guild, db, refs = e2e_env
    r_a = guild.add_role(3301, "Alpha", position=2)

    shutil.copytree(Config.CONFIG_DIR, tmp_path, dirs_exist_ok=True)
    bot_path = tmp_path / "bot.json"
    bot_data = json.loads(bot_path.read_text(encoding="utf-8"))
    bot_data["channels"]["guild_id"] = guild.id
    bot_data["roles"]["stage_1_id"] = refs["r_s1"].id
    bot_data["roles"]["stage_2_id"] = refs["r_s2"].id
    bot_data["roles"]["basic_member_role_id"] = refs["r_basic"].id
    bot_path.write_text(json.dumps(bot_data, ensure_ascii=False), encoding="utf-8")

    snapshot = Config._snapshot_domain_attrs()
    orig_dir = Config.CONFIG_DIR
    orig_token = Config.TOKEN
    orig_db = Config.DATABASE_URL
    try:
        Config.CONFIG_DIR = str(tmp_path)
        Config.TOKEN = "test-token"
        Config.DATABASE_URL = "postgresql://localhost/test"

        # Case A: button mapping missing label and using emoji_name only
        rr_path = tmp_path / "reaction_roles.json"
        rr_path.write_text(json.dumps([{
            "identifier": "no_label_btn",
            "enabled": True,
            "channel_id": refs["general"].id,
            "mode": "buttons",
            "mappings": [{"role_id": r_a.id, "emoji_name": "deleted_emote"}],
        }]), encoding="utf-8")

        Config.initialize()
        assert validate_config(Config) is not None, (
            "Validation allowed a button mapping with no label and only emoji_name (risks empty Discord 400 button)"
        )

        # Case B: duplicate role_id in the same button panel -> duplicate custom_id rr_btn:<id>
        rr_path.write_text(json.dumps([{
            "identifier": "dup_role_btn",
            "enabled": True,
            "channel_id": refs["general"].id,
            "mode": "buttons",
            "mappings": [
                {"role_id": r_a.id, "label": "First"},
                {"role_id": r_a.id, "label": "Second"},
            ],
        }]), encoding="utf-8")

        Config.initialize()
        assert validate_config(Config) is not None, (
            "Validation allowed duplicate role_id in one button panel, producing duplicate Discord custom_ids"
        )
    finally:
        Config.CONFIG_DIR = orig_dir
        Config.TOKEN = orig_token
        Config.DATABASE_URL = orig_db
        for k, v in snapshot.items():
            setattr(Config, k, v)


async def test_w10_41_disabling_posted_button_panel_stops_old_buttons_from_granting_roles(e2e_env, monkeypatch):
    bot, guild, db, refs = e2e_env
    alice = guild.add_member(111, "alice")
    r_vip = guild.add_role(3301, "VIP", position=2)

    monkeypatch.setattr(Config, "REACTION_ROLES", [{
        "identifier": "vip_panel",
        "enabled": True,
        "channel_id": refs["general"].id,
        "mode": "buttons",
        "title": "VIP",
        "description": "Click",
        "mappings": [{"role_id": r_vip.id, "label": "VIP"}],
    }])
    cog = ReactionRolesCog(bot)
    await cog.service.init_panels()
    assert len(refs["general"].messages) == 1

    # Owner disables the panel and re-initializes
    monkeypatch.setattr(Config, "REACTION_ROLES", [{
        "identifier": "vip_panel",
        "enabled": False,
        "channel_id": refs["general"].id,
        "mode": "buttons",
        "title": "VIP",
        "description": "Click",
        "mappings": [{"role_id": r_vip.id, "label": "VIP"}],
    }])
    cog2 = ReactionRolesCog(bot)
    await cog2.service.init_panels()

    inter = FakeInteraction(
        guild, alice, refs["general"],
        interaction_type=discord.InteractionType.component,
        data={"custom_id": f"rr_btn:{r_vip.id}"},
    )
    await cog2.on_interaction(inter)
    assert r_vip not in alice.roles, (
        "Disabled reaction-role panel remained uncleaned and its old button still granted the role"
    )


async def test_w10_42_partial_http_error_on_external_emoji_syncs_remaining_panel_reactions(e2e_env, monkeypatch):
    bot, guild, db, refs = e2e_env
    alice = guild.add_member(111, "alice")
    r1 = guild.add_role(3301, "Fire", position=2)
    r2 = guild.add_role(3302, "Ghost", position=2)
    r3 = guild.add_role(3303, "Star", position=2)

    monkeypatch.setattr(Config, "REACTION_ROLES", [{
        "identifier": "react_multi",
        "enabled": True,
        "channel_id": refs["general"].id,
        "mode": "reactions",
        "title": "React",
        "description": "Pick",
        "mappings": [
            {"role_id": r1.id, "emoji": "🔥"},
            {"role_id": r2.id, "emoji": "<:ext:999999999>"},
            {"role_id": r3.id, "emoji": "⭐"},
        ],
    }])

    orig_send = refs["general"].send

    async def send_with_bad_emoji(*args, **kwargs):
        msg = await orig_send(*args, **kwargs)
        orig_add = msg.add_reaction

        async def checked_add(emoji):
            if "999999999" in str(emoji):
                raise discord.HTTPException(SimpleNamespace(status=400, reason="Unknown Emoji"), "Unknown Emoji")
            await orig_add(emoji)

        monkeypatch.setattr(msg, "add_reaction", checked_add)
        return msg

    monkeypatch.setattr(refs["general"], "send", send_with_bad_emoji)

    cog = ReactionRolesCog(bot)
    await cog.service.init_panels()
    panel_msg = refs["general"].messages[-1]

    assert "🔥" in panel_msg.reactions_added
    assert "⭐" in panel_msg.reactions_added
    await cog._handle_reaction(
        SimpleNamespace(guild_id=guild.id, channel_id=refs["general"].id, message_id=panel_msg.id, user_id=alice.id, member=alice, emoji=discord.PartialEmoji(name="⭐")),
        add_role=True,
    )
    assert r3 in alice.roles


# ---------------------------------------------------------------------------
# Feature 10: Audit logging, message archive, and multi-guild isolation (43 - 48)
# ---------------------------------------------------------------------------


async def test_w10_43_secondary_guild_events_do_not_leak_into_primary_audit_logs_or_archive(e2e_env):
    bot, guild, db, refs = e2e_env
    secondary = FakeGuild(guild_id=200, name="Secondary Test Server", owner_id=99)
    other_ch = secondary.add_channel(9001, "other-general")
    stranger = secondary.add_member(888, "stranger")
    other_role = secondary.add_role(9501, "OtherRole", position=2)
    bot.guilds.append(secondary)

    archive_cog = ArchiveCog(bot)
    log_cog = LoggingCog(bot)

    other_msg = FakeMessage(99001, other_ch, stranger, content="Secret from secondary server")
    await archive_cog.on_message(other_msg)
    await archive_cog.flush_pending_messages()

    await log_cog.on_raw_message_delete(
        SimpleNamespace(guild_id=secondary.id, channel_id=other_ch.id, message_id=other_msg.id, cached_message=other_msg)
    )
    await log_cog.on_member_ban(secondary, stranger)
    await log_cog.on_guild_role_create(other_role)

    assert len(refs["logs"].messages) == 0, (
        f"Secondary guild events leaked {len(refs['logs'].messages)} audit card(s) into primary guild's #audit-logs"
    )
    archived = await db.archive.get_message(other_msg.id)
    assert archived is None, "Secondary guild message leaked into primary guild's archive table"


async def test_w10_44_mod_bot_purging_human_messages_or_deleting_channel_still_logged_when_log_bots_false(e2e_env, monkeypatch):
    bot, guild, db, refs = e2e_env
    dyno = guild.add_member(777, "Dyno", bot=True)
    alice = guild.add_member(111, "alice")
    doomed_ch = guild.add_channel(1077, "temp-chat")
    monkeypatch.setattr(Config, "LOGGING", {**Config.LOGGING, "log_bots": False})

    now = datetime.datetime.now(datetime.UTC)
    guild.audit_entries.extend([
        SimpleNamespace(
            action=discord.AuditLogAction.message_bulk_delete,
            user=dyno,
            target=SimpleNamespace(id=refs["general"].id),
            created_at=now,
        ),
        SimpleNamespace(
            action=discord.AuditLogAction.channel_delete,
            user=dyno,
            target=SimpleNamespace(id=doomed_ch.id),
            created_at=now,
        ),
    ])

    purged = [FakeMessage(7100 + i, refs["general"], alice, content=f"spam {i}") for i in range(5)]
    log_cog = LoggingCog(bot)
    await log_cog.on_raw_bulk_message_delete(
        SimpleNamespace(
            guild_id=guild.id,
            channel_id=refs["general"].id,
            message_ids=[m.id for m in purged],
            cached_messages=purged,
        )
    )
    await log_cog.on_guild_channel_delete(doomed_ch)

    assert len(refs["logs"].messages) == 2, (
        f"Mod-bot actions on human messages/channels were dropped when log_bots=False (got {len(refs['logs'].messages)} cards)"
    )


async def test_w10_45_pre_flush_uncached_edit_and_reverted_v0_v2_v1_v2_edits_log_exact_diffs(e2e_env):
    bot, guild, db, refs = e2e_env
    alice = guild.add_member(111, "alice")
    archive_cog = ArchiveCog(bot)
    bot.archive.buffering_enabled = True
    log_cog = LoggingCog(bot)

    # Case A: Pre-flush uncached edit where LoggingCog runs before ArchiveCog
    m_preflush = FakeMessage(7201, refs["general"], alice, content="before_flush_text")
    await archive_cog.on_message(m_preflush)

    edit_payload = SimpleNamespace(
        guild_id=guild.id,
        channel_id=refs["general"].id,
        message_id=m_preflush.id,
        cached_message=None,
        data={"content": "after_flush_text", "edited_timestamp": "2026-04-20T12:00:00+00:00"},
    )
    await log_cog.on_raw_message_edit(edit_payload)
    await archive_cog.on_raw_message_edit(edit_payload)

    assert len(refs["logs"].messages) == 1, (
        "Pre-flush uncached message edit was dropped when LoggingCog executed before ArchiveCog"
    )
    assert "before_flush_text" in "\n".join(_log_card_texts(refs["logs"].messages[0]))

    # Case B: Reverted edits v0 -> v2 -> v1 -> v2
    await archive_cog.flush_pending_messages()
    m_rev = FakeMessage(7202, refs["general"], alice, content="v0")
    await archive_cog.on_message(m_rev)
    await archive_cog.flush_pending_messages()

    for after_txt in ("v2", "v1", "v2"):
        p = SimpleNamespace(
            guild_id=guild.id,
            channel_id=refs["general"].id,
            message_id=m_rev.id,
            cached_message=None,
            data={"content": after_txt, "edited_timestamp": "2026-04-20T12:01:00+00:00"},
        )
        await log_cog.on_raw_message_edit(p)
        await archive_cog.on_raw_message_edit(p)

    last_card_text = "\n".join(_log_card_texts(refs["logs"].messages[-1]))
    assert "v1" in last_card_text and "v0" not in last_card_text, (
        f"Reverted edit v1->v2 served stale snapshot 'v0' instead of 'v1':\n{last_card_text}"
    )


async def test_w10_46_thread_under_audit_log_channel_skips_recursive_logging(e2e_env):
    bot, guild, db, refs = e2e_env
    mod = guild.add_member(111, "moderator")
    logs_thread = guild.add_channel(1099, "incident-discussion", channel_type=discord.ChannelType.public_thread)
    logs_thread.parent_id = refs["logs"].id
    logs_thread.parent = refs["logs"]

    msg = FakeMessage(7301, logs_thread, mod, content="Sensitive mod note")
    log_cog = LoggingCog(bot)
    await log_cog.on_raw_message_delete(
        SimpleNamespace(guild_id=guild.id, channel_id=logs_thread.id, message_id=msg.id, cached_message=msg)
    )

    assert len(refs["logs"].messages) == 0, (
        "Deleting a message inside a thread under #audit-logs triggered recursive audit logging"
    )


async def test_w10_47_polls_stickers_voice_msgs_archived_and_backfill_covers_threads_forums(e2e_env, monkeypatch):
    bot, guild, db, refs = e2e_env
    alice = guild.add_member(111, "alice")
    archive_cog = ArchiveCog(bot)
    log_cog = LoggingCog(bot)

    # Sticker-only and Poll messages with empty .content
    sticker_msg = FakeMessage(7401, refs["general"], alice, content="")
    sticker_msg.stickers = [SimpleNamespace(name="wave_hello", id=991)]
    poll_msg = FakeMessage(7402, refs["general"], alice, content="")
    poll_msg.poll = SimpleNamespace(question="Weekend game night?")

    await archive_cog.on_message(sticker_msg)
    await archive_cog.on_message(poll_msg)
    await archive_cog.flush_pending_messages()

    await log_cog.on_raw_message_delete(
        SimpleNamespace(guild_id=guild.id, channel_id=refs["general"].id, message_id=sticker_msg.id, cached_message=None)
    )
    await log_cog.on_raw_message_delete(
        SimpleNamespace(guild_id=guild.id, channel_id=refs["general"].id, message_id=poll_msg.id, cached_message=None)
    )

    sticker_card = "\n".join(_log_card_texts(refs["logs"].messages[0]))
    poll_card = "\n".join(_log_card_texts(refs["logs"].messages[1]))
    assert "wave_hello" in sticker_card, f"Deleted sticker-only message lost sticker metadata:\n{sticker_card}"
    assert "Weekend game night?" in poll_card, f"Deleted poll message lost poll question:\n{poll_card}"

    # Historical backfill should cover active threads / forum posts too
    thread_ch = guild.add_channel(1088, "forum-bug-report", channel_type=discord.ChannelType.public_thread)
    thread_msg = FakeMessage(7499, thread_ch, alice, content="Historical thread report")
    thread_ch.messages.append(thread_msg)
    guild.threads = [thread_ch]

    sync = HistoricalArchiveSync(bot)
    for _ in range(10):
        await sync.run_tick()
    assert await db.archive.get_message(thread_msg.id) is not None, (
        "HistoricalArchiveSync skipped guild threads/forum posts during backfill"
    )


async def test_w10_48_webhook_lifecycle_with_log_bots_true_and_all_bot_purge_with_log_bots_false(e2e_env, monkeypatch):
    bot, guild, db, refs = e2e_env
    monkeypatch.setattr(Config, "LOGGING", {**Config.LOGGING, "log_bots": True})

    webhook_author = SimpleNamespace(id=555555, name="GitHubHook", display_name="GitHubHook", bot=True, webhook_id=555555)
    hook_msg = FakeMessage(7501, refs["general"], webhook_author, content="Build #42 started")
    hook_msg.webhook_id = 555555

    archive_cog = ArchiveCog(bot)
    log_cog = LoggingCog(bot)
    await archive_cog.on_message(hook_msg)
    await archive_cog.flush_pending_messages()

    edit_payload = SimpleNamespace(
        guild_id=guild.id,
        channel_id=refs["general"].id,
        message_id=hook_msg.id,
        cached_message=None,
        data={"content": "Build #42 passed", "edited_timestamp": "2026-04-20T12:00:00+00:00"},
    )
    await archive_cog.on_raw_message_edit(edit_payload)
    await log_cog.on_raw_message_edit(edit_payload)
    await log_cog.on_raw_message_delete(
        SimpleNamespace(guild_id=guild.id, channel_id=refs["general"].id, message_id=hook_msg.id, cached_message=None)
    )
    assert len(refs["logs"].messages) == 2
    assert "Build #42 passed" in "\n".join(_log_card_texts(refs["logs"].messages[1]))

    # All-bot bulk purge with log_bots=False emits zero cards
    monkeypatch.setattr(Config, "LOGGING", {**Config.LOGGING, "log_bots": False})
    helper_bot = guild.add_member(777, "HelperBot", bot=True)
    bot_msgs = [FakeMessage(7510 + i, refs["general"], helper_bot, content=f"bot {i}") for i in range(4)]
    await log_cog.on_raw_bulk_message_delete(
        SimpleNamespace(
            guild_id=guild.id,
            channel_id=refs["general"].id,
            message_ids=[m.id for m in bot_msgs],
            cached_messages=bot_msgs,
        )
    )
    assert len(refs["logs"].messages) == 2


# ---------------------------------------------------------------------------
# Feature 11: Role provisioning, server export (/export) (49 - 51)
# ---------------------------------------------------------------------------


async def test_w10_49_role_provisioning_refuses_to_adopt_managed_or_protected_role_by_name(e2e_env, monkeypatch):
    bot, guild, db, refs = e2e_env
    booster_role = guild.add_role(3401, "Server Booster", position=5)
    booster_role.managed = True

    monkeypatch.setattr(Config, "ELITE_ROLES", {
        "spotify": {"role_id": 0, "name": "Server Booster", "enabled": True},
        "godgamer": {"role_id": 0, "name": "GodGamer", "enabled": False},
        "variety": {"role_id": 0, "name": "VarietyGamer", "enabled": False},
        "streamer": {"role_id": 0, "name": "StreamMaster", "enabled": False},
        "media": {"role_id": 0, "name": "MemeLord", "enabled": False},
        "hall_of_fame": {"role_id": 0, "name": "GOAT", "enabled": False},
    })

    resolved = await sync_elite_roles(guild, db.elites)
    assert resolved["spotify"] != booster_role.id, (
        "ensure_guild_role adopted a @managed 'Server Booster' role by exact name when role_id=0"
    )


async def test_w10_50_export_server_handles_member_overwrites_stage_voice_and_connect_only_role(e2e_env):
    bot, guild, db, refs = e2e_env
    owner = guild.add_member(1, "owner")
    alice = guild.add_member(111, "alice")
    dj_role = guild.add_role(3501, "DJ", position=3)

    stage = guild.add_channel(2050, "MainStage", channel_type=discord.ChannelType.stage_voice)
    stage.overwrites[guild.default_role] = discord.PermissionOverwrite(view_channel=False)
    stage.overwrites[alice] = discord.PermissionOverwrite(view_channel=True, connect=True)
    stage.overwrites[dj_role] = discord.PermissionOverwrite(connect=True)

    cog = ExportCog(bot)
    inter = FakeInteraction(guild, owner, refs["admin"])
    await cog.export_data.callback(cog, inter, section="server", days=30)

    payload = json.loads(inter.replies[0]["file"].fp.getvalue().decode("utf-8"))
    dj_entry = next(r for r in payload["server"]["roles"] if r["id"] == dj_role.id)
    stage_entry = next(c for c in payload["server"]["channels"] if c["id"] == stage.id)
    assert "#MainStage" in dj_entry["explicit_channel_access"]
    assert stage_entry["visibility"] == "private"
    assert all(r["id"] != alice.id for r in stage_entry["allowed_roles"])


async def test_w10_51_export_members_includes_unflushed_buffered_new_member(e2e_env):
    bot, guild, db, refs = e2e_env
    owner = guild.add_member(1, "owner")
    charlie = guild.add_member(333, "charlie")

    bot.activity_tracker.buffer.enabled = True
    events_cog = EventsCog(bot)
    for i in range(3):
        await events_cog.on_message(FakeMessage(7600 + i, refs["general"], charlie, content=f"hello {i}"))

    cog = ExportCog(bot)
    inter = FakeInteraction(guild, owner, refs["admin"])
    await cog.export_data.callback(cog, inter, section="members", days=30)

    payload = json.loads(inter.replies[0]["file"].fp.getvalue().decode("utf-8"))
    exported_ids = {m["user_id"] for m in payload["members"]}
    assert charlie.id in exported_ids, (
        "Newly active member in ActivityBuffer was omitted from /export section='members'"
    )


# ---------------------------------------------------------------------------
# Feature 12: Command error handlers, hot reloads, and outage buffers (52 - 54)
# ---------------------------------------------------------------------------


async def test_w10_52_slash_check_failure_cooldowns_and_post_defer_error_handler(e2e_env, monkeypatch):
    bot, guild, db, refs = e2e_env
    non_owner = guild.add_member(444, "non_owner")
    owner = guild.add_member(1, "owner")
    err_bot = _make_fake_bot_for_errors(bot)

    # 1. CheckFailure on /export for non-owner admin
    export_cog = ExportCog(bot)
    inter_perm = FakeInteraction(guild, non_owner, refs["general"])
    inter_perm.client = bot
    inter_perm.command = SimpleNamespace(qualified_name="export")
    check_fn = export_cog.export_data.checks[0]
    assert (await check_fn(inter_perm)) is False
    await err_bot._on_app_command_error(inter_perm, discord.app_commands.CheckFailure("Owner only"))
    assert inter_perm.replies[0]["content"] == Messages.ERR_NO_PERMISSION
    assert inter_perm.replies[0]["ephemeral"] is True

    # 2. CommandOnCooldown -> localized cooldown notice
    inter_cd = FakeInteraction(guild, non_owner, refs["general"])
    inter_cd.command = SimpleNamespace(qualified_name="server-analysis")
    cd_err = discord.app_commands.CommandOnCooldown(SimpleNamespace(rate=1, per=15.0), retry_after=9.2)
    await err_bot._on_app_command_error(inter_cd, cd_err)
    assert "9.2" in inter_cd.replies[0]["content"]

    # 3. Post-defer HTTPException in AdminCog.sync_slash -> delivered via followup
    admin_cog = AdminCog(bot)
    inter_sync = FakeInteraction(guild, owner, refs["admin"])
    inter_sync.command = SimpleNamespace(qualified_name="sync")

    async def fail_sync(*, guild=None):
        raise discord.HTTPException(SimpleNamespace(status=500, reason="Discord 500"), "500")

    monkeypatch.setattr(bot.tree, "sync", fail_sync)
    with pytest.raises(discord.HTTPException) as exc_sync:
        await admin_cog.sync_slash.callback(admin_cog, inter_sync, mode="guild")
    assert inter_sync.response.is_done() is True
    await err_bot._on_app_command_error(inter_sync, exc_sync.value)
    assert len(inter_sync.replies) == 1 and "500" in inter_sync.replies[0]["content"]


async def test_w10_53_live_config_reload_updates_locales_emojis_and_reaction_panels(e2e_env, tmp_path, monkeypatch):
    bot, guild, db, refs = e2e_env
    r_vip = guild.add_role(3301, "VIP", position=2)

    shutil.copytree(Config.CONFIG_DIR, tmp_path, dirs_exist_ok=True)
    bot_path = tmp_path / "bot.json"
    bot_data = json.loads(bot_path.read_text(encoding="utf-8"))
    bot_data["channels"]["guild_id"] = guild.id
    bot_data["roles"]["stage_1_id"] = refs["r_s1"].id
    bot_data["roles"]["stage_2_id"] = refs["r_s2"].id
    bot_data["roles"]["basic_member_role_id"] = refs["r_basic"].id
    bot_data["ui"]["language"] = "en"
    bot_path.write_text(json.dumps(bot_data, ensure_ascii=False), encoding="utf-8")

    snapshot = {k: getattr(Config, k) for k in dir(Config) if k.isupper()}
    orig_dir = Config.CONFIG_DIR
    try:
        Config.CONFIG_DIR = str(tmp_path)
        Config.TOKEN = "test-token"
        Config.DATABASE_URL = "postgresql://localhost/test"
        Config.initialize()
        Icons.setup(Config)
        Messages.load_language(Config.LANGUAGE)
        en_empty = Messages.LB_EMPTY

        # Edit configs on disk: switch language -> hu, custom TROPHY emoji, and add reaction panel
        bot_data["ui"]["language"] = "hu"
        bot_path.write_text(json.dumps(bot_data, ensure_ascii=False), encoding="utf-8")
        (tmp_path / "emojis.json").write_text(json.dumps({"TROPHY": "🌟"}), encoding="utf-8")
        (tmp_path / "reaction_roles.json").write_text(json.dumps([{
            "identifier": "reloaded_panel",
            "enabled": True,
            "channel_id": refs["general"].id,
            "mode": "buttons",
            "title": "Reloaded",
            "description": "Updated",
            "mappings": [{"role_id": r_vip.id, "label": "VIP"}],
        }]), encoding="utf-8")

        assert Config.reload() is True
        assert str(Icons.TROPHY) == "🌟", "Config.reload() left Icons.TROPHY stale without calling Icons.setup(Config)"
        assert en_empty != Messages.LB_EMPTY, "Config.reload() left Messages locale stale without reloading language"
    finally:
        Config.CONFIG_DIR = orig_dir
        for k, v in snapshot.items():
            setattr(Config, k, v)
        Icons.setup(Config)
        Messages.load_language("en")


async def test_w10_54_archive_db_outage_2000_cap_and_cog_unload_flush(e2e_env, monkeypatch):
    bot, guild, db, refs = e2e_env
    alice = guild.add_member(111, "alice")
    archive_cog = ArchiveCog(bot)
    bot.archive.buffering_enabled = True

    orig_insert = db.archive.insert_messages_batch

    async def db_down(_rows):
        raise asyncpg.PostgresConnectionError("DB down")

    monkeypatch.setattr(db.archive, "insert_messages_batch", db_down)

    for i in range(2050):
        await archive_cog.on_message(FakeMessage(8000 + i, refs["general"], alice, content=f"m{i}"))
        if i % 25 == 24:
            await asyncio.sleep(0)

    await archive_cog.flush_pending_messages()
    assert len(bot.archive.pending_messages) == 2000
    assert bot.archive.pending_messages[0][0] == 8050
    assert bot.archive.pending_messages[-1][0] == 10049

    # Restore DB and test ArchiveCog.cog_unload() background flush
    monkeypatch.setattr(db.archive, "insert_messages_batch", orig_insert)
    await archive_cog.cog_unload()
    await asyncio.sleep(0.05)

    assert len(bot.archive.pending_messages) == 0
    assert await db.archive.get_message(8050) is not None
    assert await db.archive.get_message(10049) is not None
    assert await db.archive.get_message(8000) is None
