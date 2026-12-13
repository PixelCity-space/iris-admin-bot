"""Tests verifying fail-fast behavior and data-loss prevention across config, UI, and cogs."""

import json
import logging
from types import SimpleNamespace

import discord
from discord.ext import commands
import pytest

from iris.bot import IrisBot
from iris.config import Config, Messages
from iris.config import i18n
from iris.discord.cogs.archive import ArchiveCog
from iris.discord.cogs.logging import LoggingCog
from iris.discord.cogs.reaction_roles import ReactionRolesCog
from iris.services.notifications import NotificationService
from iris.ui.icons import Icons
from iris.ui.views import ModernElitesView
from tests.e2e.harness import FakeMessage


def test_config_read_json_fails_fast_on_missing_or_corrupt_file(tmp_path, monkeypatch):
    monkeypatch.setattr(Config, "CONFIG_DIR", str(tmp_path))

    with pytest.raises(FileNotFoundError):
        Config._read_json("missing.json", {})

    bad_file = tmp_path / "broken.json"
    bad_file.write_text("{invalid json", encoding="utf-8")
    with pytest.raises(json.JSONDecodeError):
        Config._read_json("broken.json", {})


def test_config_validate_requires_database_url(monkeypatch):
    monkeypatch.setattr(Config, "TOKEN", "fake-token")
    monkeypatch.setattr(Config, "DATABASE_URL", "")
    monkeypatch.setattr(Config, "STAGE_1_ROLE_ID", 1)
    monkeypatch.setattr(Config, "STAGE_2_ROLE_ID", 2)

    err = Config.validate()
    assert err is not None and "DATABASE_URL" in err


def test_i18n_fails_fast_on_missing_locales_or_unknown_language(tmp_path, monkeypatch):
    monkeypatch.setattr(Config, "LOCALES_DIR", str(tmp_path / "nonexistent"))
    with pytest.raises(FileNotFoundError):
        i18n.load_locales()

    monkeypatch.setattr(Config, "LOCALES_DIR", str(tmp_path))
    (tmp_path / "en.json").write_text('{"OK": "ok"}', encoding="utf-8")
    try:
        with pytest.raises(ValueError, match="not found in locales"):
            Messages.load_language("zz")
    finally:
        # Restore real project locales cleanly for subsequent tests.
        monkeypatch.undo()
        Messages.load_language(Config.LANGUAGE)


def test_icons_setup_rejects_malformed_custom_emoji():
    bad_cfg = SimpleNamespace(EMOJIS={"CHART": "<:broken>"})
    with pytest.raises(ValueError, match="Malformed custom emoji"):
        Icons.setup(bad_cfg)
    Icons.setup(Config)


async def test_archive_flush_requeues_batch_on_db_failure(e2e_env, monkeypatch):
    bot, guild, db, refs = e2e_env
    alice = guild.add_member(111, "alice")
    cog = ArchiveCog(bot)

    cog.cog_load()
    try:
        msg = FakeMessage(30001, refs["general"], alice, content="do not lose me")
        await cog.on_message(msg)
        assert len(cog._pending_messages) == 1

        async def fail_batch(records):
            raise RuntimeError("transient DB error")

        monkeypatch.setattr(db.archive, "insert_messages_batch", fail_batch)
        await cog.flush_pending_messages()
        # Message must still be queued after failed flush.
        assert len(cog._pending_messages) == 1
        assert cog._pending_messages[0][0] == 30001

        # Next flush succeeds once DB recovers.
        monkeypatch.undo()
        await cog.flush_pending_messages()
        assert len(cog._pending_messages) == 0
        stored = await db.archive.get_message(30001)
        assert stored is not None and stored["content"] == "do not lose me"
    finally:
        cog.cog_unload()


async def test_reaction_roles_forbidden_fetch_does_not_duplicate_panel(e2e_env, monkeypatch):
    bot, guild, db, refs = e2e_env
    ch = refs["general"]
    role = guild.add_role(4100, "Gamer", position=2)
    await db.reaction_roles.save_reaction_role_message(guild.id, "rr_perm", ch.id, 777777)

    # Bot can send_messages, but lacks read_message_history so fetch_message raises Forbidden.
    ch.bot_permissions = discord.Permissions(view_channel=True, send_messages=True, read_message_history=False)
    monkeypatch.setattr(
        Config,
        "REACTION_ROLES",
        [
            {
                "identifier": "rr_perm",
                "channel_id": ch.id,
                "mode": "buttons",
                "mappings": [{"role_id": role.id, "label": "Gamer"}],
            }
        ],
    )

    cog = ReactionRolesCog(bot)
    await cog.init_reaction_roles()

    assert len(ch.messages) == 0
    saved = await db.reaction_roles.get_reaction_role_message(guild.id, "rr_perm")
    assert saved == (ch.id, 777777)


def test_modern_elites_view_fails_fast_on_invalid_data(e2e_env):
    _bot, guild, _db, _refs = e2e_env
    # Invalid tuple shape (expected 3 elements per entry) must raise instead of creating an empty view.
    with pytest.raises(ValueError):
        ModernElitesView(guild, {"spotify": ("bad_tuple",)})


async def test_bot_on_command_error_logs_prefix_failures(e2e_env, caplog):
    bot, guild, _db, _refs = e2e_env
    alice = guild.add_member(111, "alice")
    ctx = SimpleNamespace(command="sync_iris", author=alice, guild=guild)
    err = commands.CommandInvokeError(RuntimeError("boom in prefix cmd"))

    with caplog.at_level(logging.ERROR, logger="ActivityBot"):
        await IrisBot.on_command_error(bot, ctx, err)

    assert any("boom in prefix cmd" in r.message for r in caplog.records)


async def test_silent_config_skips_emit_deduped_warnings(e2e_env, monkeypatch, caplog):
    bot, guild, _db, _refs = e2e_env
    alice = guild.add_member(111, "alice")

    # 1. Missing audit log channel warns once instead of spamming.
    monkeypatch.setitem(Config.LOGGING, "global_channel_id", 987654321)
    log_cog = LoggingCog(bot)
    with caplog.at_level(logging.WARNING, logger="ActivityBot"):
        assert log_cog.get_log_channel("message_delete") is None
        assert log_cog.get_log_channel("message_delete") is None
    assert sum("987654321" in r.message for r in caplog.records) == 1

    # 2. Missing Stage 1 role warns once.
    caplog.clear()
    monkeypatch.setattr(Config, "STAGE_1_ROLE_ID", 999888777)
    with caplog.at_level(logging.WARNING, logger="ActivityBot"):
        await bot.inactivity.run_inactivity_check([guild])
        await bot.inactivity.run_inactivity_check([guild])
    assert sum("999888777" in r.message for r in caplog.records) == 1

    # 3. Enabled notification with channel_id=0 warns.
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="ActivityBot"):
        await NotificationService.send_notification(alice, {"enabled": True, "channel_id": 0})
    assert any("channel_id is not configured" in r.message for r in caplog.records)

    # 4. Unresolvable reaction role name / emoji name warns.
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="ActivityBot"):
        ReactionRolesCog._resolve_mappings(guild, [{"role_name": "MissingRole", "emoji_name": "MissingEmoji"}])
    assert any("MissingRole" in r.message for r in caplog.records)
    assert any("MissingEmoji" in r.message for r in caplog.records)

