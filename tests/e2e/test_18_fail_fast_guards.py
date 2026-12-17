"""Tests verifying fail-fast behavior and data-loss prevention across config, UI, and cogs."""

import asyncio
import datetime
import json
import logging
import shutil
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import asyncpg
import discord
import pytest
from discord.ext import commands

import main as entrypoint
from iris.bot import IrisBot
from iris.config import Config, Messages, i18n
from iris.config.logging import configure_log_level
from iris.config.logging import log as activity_log
from iris.config.store import read_config_json
from iris.discord.cogs.analytics import AnalyticsCog
from iris.discord.cogs.archive import ArchiveCog
from iris.discord.cogs.elites import ElitesCog
from iris.discord.cogs.events import EventsCog
from iris.discord.cogs.logging import LoggingCog
from iris.discord.cogs.presence import PresenceCog
from iris.discord.cogs.reaction_roles import ReactionRolesCog
from iris.discord.cogs.stats import StatsCog
from iris.discord.role_provisioning import sync_elite_roles
from iris.discord.role_sync import safe_edit_member_roles
from iris.rendering.cards import _load_font, hex_to_rgba
from iris.rendering.charts import draw_peak_heatmap
from iris.services.analytics import AnalyticsService
from iris.services.exporter import ServerExporter
from iris.services.notifications import NotificationService
from iris.services.reaction_roles import ReactionRolesService
from iris.services.voice_tracker import VoiceTracker
from iris.ui.icons import Icons
from iris.ui.panels import build_reaction_role_panel_view
from iris.ui.spotlight import ModernElitesView
from iris.utils import ensure_utc, parse_color, to_naive_utc
from tests.e2e.fakes import FakeInteraction, FakeMessage


def test_config_read_json_fails_fast_on_missing_or_corrupt_file(tmp_path):
    with pytest.raises(FileNotFoundError):
        read_config_json(str(tmp_path), "missing.json")

    bad_file = tmp_path / "broken.json"
    bad_file.write_text("{invalid json", encoding="utf-8")
    with pytest.raises(json.JSONDecodeError):
        read_config_json(str(tmp_path), "broken.json")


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

    await cog.cog_load()
    try:
        msg = FakeMessage(30001, refs["general"], alice, content="do not lose me")
        await cog.on_message(msg)
        assert len(bot.archive.pending_messages) == 1

        async def fail_batch(records):
            raise RuntimeError("transient DB error")

        monkeypatch.setattr(db.archive, "insert_messages_batch", fail_batch)
        await cog.flush_pending_messages()
        # Message must still be queued after failed flush.
        assert len(bot.archive.pending_messages) == 1
        assert bot.archive.pending_messages[0][0] == 30001

        # Next flush succeeds once DB recovers.
        monkeypatch.undo()
        await cog.flush_pending_messages()
        assert len(bot.archive.pending_messages) == 0
        stored = await db.archive.get_message(30001)
        assert stored is not None and stored["content"] == "do not lose me"
    finally:
        await cog.cog_unload()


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
    await cog.service.init_panels()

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
        ReactionRolesService.resolve_mappings(guild, [{"role_name": "MissingRole", "emoji_name": "MissingEmoji"}])
    assert any("MissingRole" in r.message for r in caplog.records)
    assert any("MissingEmoji" in r.message for r in caplog.records)


def test_configure_log_level_valid_and_invalid_raises():
    orig_level = activity_log.level
    try:
        assert configure_log_level("debug") == logging.DEBUG
        assert activity_log.level == logging.DEBUG

        with pytest.raises(ValueError, match="Invalid LOG_LEVEL"):
            configure_log_level("NOPE")
        assert activity_log.level == logging.DEBUG
    finally:
        activity_log.setLevel(orig_level)


async def test_server_analysis_logs_errors_and_handles_unknown_type(e2e_env, monkeypatch, caplog):
    bot, guild, db, _refs = e2e_env
    alice = guild.add_member(111, "alice")
    cog = AnalyticsCog(bot)

    async def boom(*_args, **_kwargs):
        raise RuntimeError("analytics boom")

    monkeypatch.setattr(db.analytics, "get_voice_usage_raw", boom)
    inter1 = FakeInteraction(guild, alice)
    with caplog.at_level(logging.ERROR, logger="ActivityBot"):
        await cog.server_analysis.callback(cog, inter1, type="voice", timeframe="30")
    assert any("Error in /server-analysis" in r.message and "analytics boom" in r.message for r in caplog.records)
    assert len(inter1.replies) == 1

    caplog.clear()
    inter2 = FakeInteraction(guild, alice)
    with caplog.at_level(logging.WARNING, logger="ActivityBot"):
        await cog.server_analysis.callback(cog, inter2, type="nonexistent", timeframe="30")
    assert any("Unknown server-analysis type" in r.message for r in caplog.records)
    assert len(inter2.replies) == 1


async def test_audit_log_and_author_lookup_survive_transient_http_errors(e2e_env, monkeypatch, caplog):
    bot, guild, _db, refs = e2e_env
    alice = guild.add_member(111, "alice")
    guild.me = guild.add_member(9999, "Iris", bot=True, roles=[guild.default_role, refs["r_bot_top"]])

    async def http_err_audit(*_args, **_kwargs):
        raise discord.HTTPException(SimpleNamespace(status=502, reason="Bad Gateway"), "bad gateway")
        yield  # pragma: no cover

    monkeypatch.setattr(guild, "audit_logs", http_err_audit)
    log_cog = LoggingCog(bot)
    with caplog.at_level(logging.WARNING, logger="ActivityBot"):
        await log_cog.on_member_ban(guild, alice)
    assert any("HTTP error reading audit logs" in r.message for r in caplog.records)
    assert len(refs["logs"].messages) == 1

    async def http_err_fetch(_mid: int):
        raise discord.HTTPException(cast(Any, SimpleNamespace(status=503, reason="Unavailable")), "unavailable")

    monkeypatch.setattr(refs["general"], "fetch_message", http_err_fetch)
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="ActivityBot"):
        res = await bot.activity_tracker.resolve_message_author_info(refs["general"], 88801)
    assert res is None
    assert any("HTTP error fetching msg 88801" in r.message for r in caplog.records)
    assert 88801 not in bot.activity_tracker._missing_msg_cache


async def test_reaction_role_button_logs_forbidden_cleanly(e2e_env, caplog):
    bot, guild, _db, _refs = e2e_env
    high_role = guild.add_role(4200, "AdminRole", position=100)
    alice = guild.add_member(111, "alice")
    cog = ReactionRolesCog(bot)

    inter = FakeInteraction(
        guild,
        alice,
        interaction_type=discord.InteractionType.component,
        data={"custom_id": f"rr_btn:{high_role.id}"},
    )
    with caplog.at_level(logging.WARNING, logger="ActivityBot"):
        await cog.on_interaction(inter)
    assert any("Forbidden: Could not manage reaction-role button" in r.message for r in caplog.records)
    assert len(inter.replies) == 1


def test_config_load_and_validate_fail_fast_on_structural_and_semantic_errors(tmp_path, monkeypatch):
    # Wrong root JSON types must raise TypeError instead of silently resetting subsystems.
    for fname, content in (
        ("bot.json", "[]"),
        ("activity.json", "{}"),
        ("elites.json", "{}"),
        ("notifications.json", "{}"),
        ("reaction_roles.json", "{}"),
        ("logging.json", "{}"),
        ("emojis.json", "{}"),
    ):
        (tmp_path / fname).write_text(content, encoding="utf-8")

    monkeypatch.setattr(Config, "CONFIG_DIR", str(tmp_path))
    with pytest.raises(TypeError):
        Config._load_all()
    monkeypatch.undo()
    Config.initialize()

    # Semantic validation failures in Config.validate()
    monkeypatch.setattr(Config, "TOKEN", "fake-token")
    monkeypatch.setattr(Config, "DATABASE_URL", "postgresql://user:pass@localhost:5432/iris")
    monkeypatch.setattr(Config, "STAGE_1_ROLE_ID", 1)
    monkeypatch.setattr(Config, "STAGE_2_ROLE_ID", 2)
    monkeypatch.setattr(Config, "BASIC_MEMBER_ROLE_ID", 3)
    monkeypatch.setattr(Config, "GUILD_ID", 100)

    monkeypatch.setattr(Config, "POINTS_MESSAGE_SCALE", 0)
    assert "points_message_scale" in (Config.validate() or "")
    monkeypatch.setattr(Config, "POINTS_MESSAGE_SCALE", 50)

    monkeypatch.setattr(Config, "MEDIA_PATTERNS", ["[unclosed("])
    assert "media.patterns" in (Config.validate() or "")
    monkeypatch.setattr(Config, "MEDIA_PATTERNS", [])

    monkeypatch.setattr(Config, "USER_MAPPING", {10: 20, 20: 30})
    assert "user_mapping" in (Config.validate() or "")
    monkeypatch.setattr(Config, "USER_MAPPING", {})

    monkeypatch.setattr(Config, "PRESENCE_ROTATION", ["typo_category"])
    assert "presence_rotation" in (Config.validate() or "")
    monkeypatch.setattr(Config, "PRESENCE_ROTATION", ["stats"])

    monkeypatch.setattr(Config, "REACTION_ROLES", [{"channel_id": 1001, "mode": "buttons"}])
    assert "identifier" in (Config.validate() or "")

    monkeypatch.setattr(
        Config,
        "REACTION_ROLES",
        [{"identifier": "dup", "channel_id": 1001, "mode": "typo"}],
    )
    assert "mode" in (Config.validate() or "")


def test_i18n_parity_and_missing_key_fail_fast(tmp_path, monkeypatch):
    monkeypatch.setattr(Config, "LOCALES_DIR", str(tmp_path))
    (tmp_path / "en.json").write_text('{"A": "hello {name}", "B": "bye"}', encoding="utf-8")
    (tmp_path / "hu.json").write_text('{"A": "szia {name}"}', encoding="utf-8")

    try:
        with pytest.raises(ValueError, match="missing 1 translation key"):
            i18n.load_locales()

        (tmp_path / "hu.json").write_text('{"A": "szia {name}", "B": "viszlát"}', encoding="utf-8")
        Messages.load_language("hu")
        with pytest.raises(KeyError):
            i18n.t("NON_EXISTENT_KEY")
        with pytest.raises(KeyError):
            i18n.t("A", wrong_arg="x")
        with pytest.raises(ValueError, match="Unsupported leaderboard timeframe"):
            Messages.get_lb_title("quarterly")
    finally:
        monkeypatch.undo()
        Messages.load_language(Config.LANGUAGE)


async def test_domain_enums_and_panels_fail_fast_on_unknown_values(e2e_env):
    bot, guild, db, _refs = e2e_env
    exporter = ServerExporter(db)

    with pytest.raises(ValueError, match="Unsupported export section"):
        await exporter.build_export(guild, section="unknown_section")

    with pytest.raises(ValueError, match="Unsupported leaderboard timeframe"):
        await bot.engine.get_leaderboard(guild, timeframe="yearly")

    with pytest.raises(ValueError, match="Unsupported game stats timeframe"):
        await db.games.get_game_stats_report(guild.id, timeframe="yearly")

    with pytest.raises(ValueError, match="Unsupported reaction role panel mode"):
        build_reaction_role_panel_view({"identifier": "p1", "mode": "dropdown"}, [], "Iris")

    with pytest.raises(ValueError, match="Unsupported button style"):
        build_reaction_role_panel_view(
            {"identifier": "p1", "mode": "buttons"},
            [{"role_id": 123, "label": "X", "style": "neon"}],
            "Iris",
        )


async def test_reaction_roles_missing_or_duplicate_identifier_never_posts_panel(e2e_env, monkeypatch, caplog):
    bot, guild, db, refs = e2e_env
    role = guild.add_role(4300, "Voter", position=2)
    ch = refs["general"]

    monkeypatch.setattr(
        Config,
        "REACTION_ROLES",
        [
            {"channel_id": ch.id, "mode": "buttons", "mappings": [{"role_id": role.id, "label": "A"}]},
            {"identifier": "same_id", "channel_id": ch.id, "mode": "buttons", "mappings": [{"role_id": role.id, "label": "B"}]},
            {"identifier": "same_id", "channel_id": ch.id, "mode": "buttons", "mappings": [{"role_id": role.id, "label": "C"}]},
        ],
    )

    cog = ReactionRolesCog(bot)
    with caplog.at_level(logging.ERROR, logger="ActivityBot"):
        await cog.service.init_panels()

    assert len(ch.messages) == 1
    assert await db.reaction_roles.get_reaction_role_message(guild.id, "rr_menu_0") is None
    assert any("missing a valid 'identifier'" in r.message for r in caplog.records)
    assert any("Duplicate reaction role identifier" in r.message for r in caplog.records)


async def test_voice_multiplier_required_and_qualified_state_survives_reconcile(e2e_env):
    bot, guild, db, refs = e2e_env
    alice = guild.add_member(111, "alice")
    bob = guild.add_member(222, "bob")

    now = datetime.datetime.now(datetime.UTC)
    await db.voice.start_voice_session(alice.id, guild.id, refs["voice1"].id, now - datetime.timedelta(minutes=25), 2.0, False, None, is_qualified=True)

    with pytest.raises(ValueError, match="multiplier must not be None"):
        await db.voice.finalize_voice_session_tx(alice.id, guild.id, refs["voice1"].id, now, None, False, None, True)

    # Bob was qualified in DB and disconnected while bot was offline -> reconcile must preserve qualified_voice_minutes.
    await db.voice.start_voice_session(bob.id, guild.id, refs["voice1"].id, now - datetime.timedelta(minutes=25), 2.0, False, None, is_qualified=True)
    cog = EventsCog(bot)
    await cog.on_ready()

    bob_data = await db.activity.get_user_data(bob.id, guild.id)
    assert bob_data is not None
    assert bob_data["qualified_voice_minutes"] >= 24.5


async def test_elites_unresolved_role_does_not_record_phantom_win(e2e_env, monkeypatch, caplog):
    bot, guild, db, _refs = e2e_env
    alice = guild.add_member(111, "alice")
    r_spot = guild.add_role(6001, "SpotiViber", position=2)

    monkeypatch.setattr(
        Config,
        "ELITE_ROLES",
        {
            "spotify": {"role_id": r_spot.id, "name": "SpotiViber", "color": "0x1DB954"},
            "godgamer": {"role_id": 60999, "name": "BrokenGamer", "color": "0xE74C3C"},
        },
    )

    async def forbidden_create_role(**_kwargs):
        raise discord.Forbidden(SimpleNamespace(status=403, reason="Forbidden"), "No manage_roles")

    monkeypatch.setattr(guild, "create_role", forbidden_create_role)

    day = datetime.date(2026, 12, 10)
    async with db.pool.acquire() as conn:
        await conn.execute(
            "INSERT INTO daily_stats (user_id, guild_id, channel_id, date, spotify_minutes, game_minutes) VALUES ($1, $2, 0, $3, 90, 200)",
            alice.id,
            guild.id,
            day,
        )

    monday = datetime.datetime(2026, 12, 14, 0, 15, tzinfo=datetime.UTC)
    cog = ElitesCog(bot)
    with caplog.at_level(logging.ERROR, logger="ActivityBot"):
        await cog.service.run_weekly_elites(guild, now=monday)

    wins = await db.elites.get_elite_wins(alice.id, guild.id)
    assert wins.get("spotify") == 1
    assert "gamer_total" not in wins
    assert any("Cannot record Elite win" in r.message for r in caplog.records)


async def test_unknown_component_actions_log_and_reply_safely(e2e_env, caplog):
    bot, guild, _db, _refs = e2e_env
    alice = guild.add_member(111, "alice")
    stats_cog = StatsCog(bot)
    elites_cog = ElitesCog(bot)

    inter_stats = FakeInteraction(
        guild, alice, interaction_type=discord.InteractionType.component, data={"custom_id": "top:alltime:bad_action"}
    )
    inter_stats_legacy = FakeInteraction(
        guild, alice, interaction_type=discord.InteractionType.component, data={"custom_id": "top:bad_action"}
    )
    inter_elites = FakeInteraction(
        guild, alice, interaction_type=discord.InteractionType.component, data={"custom_id": "elites:bad_tab"}
    )

    with caplog.at_level(logging.WARNING, logger="ActivityBot"):
        await stats_cog.on_interaction(inter_stats)
        await stats_cog.on_interaction(inter_stats_legacy)
        await elites_cog.on_interaction(inter_elites)

    assert len(inter_stats.replies) == 1 and inter_stats.replies[0]["ephemeral"] is True
    assert len(inter_stats_legacy.replies) == 1 and inter_stats_legacy.replies[0]["ephemeral"] is True
    assert len(inter_elites.replies) == 1 and inter_elites.replies[0]["ephemeral"] is True
    assert any("Unknown stats component action 'bad_action'" in r.message for r in caplog.records)
    assert any("Malformed stats component custom_id 'top:bad_action'" in r.message for r in caplog.records)
    assert any("Unknown elites tab 'bad_tab'" in r.message for r in caplog.records)


async def test_safe_edit_member_roles_and_embed_missing_image_log_context(e2e_env, monkeypatch, caplog):
    _bot, guild, _db, refs = e2e_env
    alice = guild.add_member(111, "alice")
    role = guild.add_role(4400, "VIP", position=2)

    async def http_err_add(*_args, **_kwargs):
        raise discord.HTTPException(SimpleNamespace(status=503, reason="Unavailable"), "unavailable")

    monkeypatch.setattr(alice, "add_roles", http_err_add)
    with caplog.at_level(logging.ERROR, logger="ActivityBot"):
        ok = await safe_edit_member_roles(alice, add=(role,), role_label="test role")
    assert ok is False
    assert any(
        "HTTP error updating test role" in r.message and str(alice.id) in r.message and str(role.id) in r.message
        for r in caplog.records
    )

    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="ActivityBot"):
        await NotificationService.send_notification(
            alice,
            {
                "enabled": True,
                "mode": "embed",
                "channel_id": refs["welcome"].id,
                "title": "Hi",
                "description": "Hello {user.name}",
                "images": ["assets/images/does_not_exist_999.png"],
            },
        )
    assert any("Notification embed image file not found" in r.message for r in caplog.records)
    assert len(refs["welcome"].messages) == 1


def test_example_configs_load_validate_and_init_does_not_overwrite(tmp_path, monkeypatch):
    real_root = Path(Config.ROOT_DIR)
    (tmp_path / ".env.example").write_text((real_root / ".env.example").read_text(encoding="utf-8"), encoding="utf-8")
    cfg_dst = tmp_path / "config"
    cfg_dst.mkdir()
    for src in (real_root / "config").glob("*.example.json"):
        shutil.copyfile(src, cfg_dst / src.name)

    # Pre-create one existing config to verify --init preserves user customizations unless force=True.
    custom_bot = cfg_dst / "bot.json"
    custom_bot.write_text('{"custom": true}', encoding="utf-8")

    created, skipped = entrypoint.init_local_configs(tmp_path, force=False)
    assert custom_bot in skipped
    assert json.loads(custom_bot.read_text(encoding="utf-8")) == {"custom": True}
    assert (tmp_path / ".env").is_file()
    assert len(created) == 7  # .env + 6 remaining example configs

    # Now overwrite with clean example templates and validate full Config + Icons + i18n pipeline.
    entrypoint.init_local_configs(tmp_path, force=True)
    monkeypatch.setattr(Config, "CONFIG_DIR", str(cfg_dst))
    try:
        Config._load_all()
        Icons.setup(Config)
        Messages.load_language(Config.LANGUAGE)
        monkeypatch.setattr(Config, "TOKEN", "example-token")
        monkeypatch.setattr(Config, "DATABASE_URL", "postgresql://user:pass@localhost:5432/iris")
        monkeypatch.setattr(Config, "GUILD_ID", 123456789)
        assert Config.validate() is None
    finally:
        monkeypatch.undo()
        Config.initialize()
        Icons.setup(Config)
        Messages.load_language(Config.LANGUAGE)


async def test_logging_and_task_error_resilience(e2e_env, monkeypatch, caplog):
    bot, guild, db, refs = e2e_env
    alice = guild.add_member(111, "alice")

    # 1. discord logger is attached to ActivityBot handlers at WARNING level.
    discord_logger = logging.getLogger("discord")
    assert discord_logger.level == logging.WARNING
    assert len(discord_logger.handlers) > 0

    # 2. HistoricalArchiveSync catches DB errors during _pick_next_channel instead of killing the task loop.
    archive_cog = ArchiveCog(bot)

    async def broken_states(_gid):
        raise RuntimeError("transient sync state DB error")

    monkeypatch.setattr(db.archive, "get_sync_states_for_guild", broken_states)
    caplog.clear()
    with caplog.at_level(logging.ERROR, logger="ActivityBot"):
        delay = await archive_cog.historical_sync.run_tick()
    assert delay == 10.0
    assert any("Error during historical sync for channel_selection" in r.message for r in caplog.records)

    # 3. Missing button role warns in server logs instead of silently failing.
    rr_cog = ReactionRolesCog(bot)
    inter = FakeInteraction(
        guild,
        alice,
        interaction_type=discord.InteractionType.component,
        data={"custom_id": "rr_btn:999999"},
    )
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="ActivityBot"):
        await rr_cog.on_interaction(inter)
    assert any("target role 999999 not found" in r.message for r in caplog.records)
    assert len(inter.replies) == 1

    # 4. GameTracker._assign_game_role returns False when role edit fails (does not mark bot_assigned=True).
    high_game_role = guild.add_role(6099, "WoW", position=100)
    assert high_game_role.name == "WoW"
    assigned = await bot.tracker._assign_game_role(alice, alice.id, "WoW", [alice])
    assert assigned is False

    # 5. hex_to_rgba warns on invalid non-6/8-char color strings as well.
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="ActivityBot"):
        res = hex_to_rgba("#fff", default=(1, 2, 3, 255))
    assert res == (1, 2, 3, 255)
    assert any("Invalid hex color '#fff'" in r.message for r in caplog.records)


def test_color_datetime_and_config_reload_fail_fast(tmp_path, monkeypatch):
    # parse_color handles RGB ints without decimal->hex reinterpretation and rejects invalid strict inputs.
    assert parse_color(0x3498DB, strict=True) == 0x3498DB
    with pytest.raises(ValueError):
        parse_color(0x1000000, strict=True)
    with pytest.raises(ValueError):
        parse_color("not-a-color", strict=True)

    # Datetime helpers reject wrong types rather than passing them through untouched.
    with pytest.raises(TypeError):
        ensure_utc(cast(Any, "2026-12-13"))
    with pytest.raises(TypeError):
        to_naive_utc(cast(Any, datetime.date(2026, 12, 13)))

    # Empty role_sync or broken reaction role mappings are caught by Config.validate().
    monkeypatch.setattr(Config, "TOKEN", "fake-token")
    monkeypatch.setattr(Config, "DATABASE_URL", "postgresql://user:pass@localhost:5432/iris")
    monkeypatch.setattr(Config, "GUILD_ID", 100)
    monkeypatch.setattr(Config, "STAGE_1_ROLE_ID", 0)
    monkeypatch.setattr(Config, "STAGE_2_ROLE_ID", 2)
    monkeypatch.setattr(Config, "ROLE_SYNC", {"stage_1": {}})
    assert Config.validate() is not None

    monkeypatch.setattr(Config, "STAGE_1_ROLE_ID", 1)
    monkeypatch.setattr(Config, "ROLE_SYNC", {})
    monkeypatch.setattr(Config, "REACTION_ROLES", [{"identifier": "rr", "channel_id": 1001, "mode": "reactions", "mappings": "bad"}])
    assert "mappings" in (Config.validate() or "")

    # Config.reload() rolls back atomically when a file fails to parse.
    orig_prefix = Config.PREFIX
    (tmp_path / "bot.json").write_text("{broken json", encoding="utf-8")
    monkeypatch.setattr(Config, "CONFIG_DIR", str(tmp_path))
    with pytest.raises(json.JSONDecodeError):
        Config.reload()
    assert orig_prefix == Config.PREFIX


async def test_query_cutoffs_rendering_and_notifications_fail_fast(e2e_env):
    _bot, guild, db, _refs = e2e_env
    alice = guild.add_member(111, "alice")

    for bad_tf in ("0", "-7"):
        with pytest.raises(ValueError):
            AnalyticsService.parse_timeframe(bad_tf)
    with pytest.raises(ValueError):
        await db.analytics.get_peak_activity_raw(guild.id, days=0)
    with pytest.raises(ValueError):
        await db.stats.get_user_rank(alice.id, guild.id, days=0)
    with pytest.raises(ValueError):
        await db.stats.get_leaderboard_data(guild.id, limit=0)
    with pytest.raises(ValueError):
        await db.games.get_game_stats_report(guild.id, limit=0)
    with pytest.raises(ValueError):
        await ServerExporter(db).build_export(guild, days=0)
    with pytest.raises(ValueError):
        draw_peak_heatmap([(9, 12, 3)], "Title", "X", "Y", ["Sun", "Mon", "Tue", "Wed", "Thu", "Fri", "Sat"], "Cbar")
    with pytest.raises(OSError):
        _load_font("nonexistent_font_file_999.ttf", 14)
    with pytest.raises(ValueError, match="Unsupported notification mode"):
        await NotificationService.send_notification(alice, {"enabled": True, "channel_id": 1001, "mode": "sms"})


async def test_presence_scope_voice_reconcile_and_elites_fail_fast(e2e_env, monkeypatch):
    bot, guild, db, refs = e2e_env
    alice = guild.add_member(111, "alice")
    other_guild = SimpleNamespace(id=999, name="Other", members=[], afk_channel=None)
    bot.guilds.insert(0, other_guild)  # Other guild is first in bot.guilds, Config.GUILD_ID is still guild.id!

    day = datetime.date(2026, 12, 10)
    await db.games.add_game_minutes(alice.id, guild.id, "WoW", 120.0)
    monkeypatch.setattr(Config, "PRESENCE_ROTATION", ["games"])
    pres_cog = PresenceCog(bot)
    await pres_cog.presence_task.coro(pres_cog)
    assert any("WoW" in act.name for act in bot.presence_history)

    monkeypatch.setattr(Config, "PRESENCE_ROTATION", ["unknown_cat"])
    pres_bad = PresenceCog(bot)
    with pytest.raises(ValueError, match="Unknown presence rotation category"):
        await pres_bad.presence_task.coro(pres_bad)

    # Null role_id resolves via role_name, and failed elite role replacement does NOT delete existing DB role.
    gamer_role = guild.add_role(6002, "Gamer", position=2)
    resolved = ReactionRolesService.resolve_mappings(guild, [{"role_id": None, "role_name": "Gamer"}])
    assert resolved[0]["role_id"] == gamer_role.id

    existing_spot = guild.add_role(6003, "SpotiViber", position=2)
    await db.elites.upsert_elite_role_states_batch(guild.id, {"spotify": existing_spot.id})
    monkeypatch.setattr(Config, "ELITE_ROLES", {"spotify": {"role_id": 69999, "name": "MissingTarget", "color": "0x1DB954"}})

    async def no_create(**_kw):
        raise discord.Forbidden(SimpleNamespace(status=403, reason="Forbidden"), "No manage_roles")

    monkeypatch.setattr(guild, "create_role", no_create)
    await sync_elite_roles(guild, db.elites)
    assert guild.get_role(existing_spot.id) is not None

    # Elites HTTP failure on role grant must NOT lock out today's weekly run date in DB.
    monkeypatch.setattr(Config, "ELITE_ROLES", {"spotify": {"role_id": existing_spot.id, "name": "SpotiViber", "color": "0x1DB954"}})
    async with db.pool.acquire() as conn:
        await conn.execute(
            "INSERT INTO daily_stats (user_id, guild_id, channel_id, date, spotify_minutes) VALUES ($1, $2, 0, $3, 90)",
            alice.id,
            guild.id,
            day,
        )

    async def http_boom(*_args, **_kwargs):
        raise discord.HTTPException(SimpleNamespace(status=503, reason="Unavailable"), "unavailable")

    monkeypatch.setattr(alice, "add_roles", http_boom)
    monday = datetime.datetime(2026, 12, 14, 0, 15, tzinfo=datetime.UTC)
    with pytest.raises(discord.HTTPException):
        await ElitesCog(bot).service.run_weekly_elites(guild, now=monday)
    assert await db.elites.get_last_elites_run_date(guild.id) is None

    # Voice reconcile preserves channel_id and cleans up departed member sessions.
    t_old = datetime.datetime.now(datetime.UTC) - datetime.timedelta(minutes=20)
    await db.voice.start_voice_session(999991, guild.id, refs["voice1"].id, t_old, 1.0, False, None, True)
    vt = VoiceTracker(bot)
    db_vs = await db.voice.get_active_voice_sessions()
    await vt.reconcile_guild_on_ready(guild, [alice], db_vs, datetime.datetime.now(datetime.UTC))
    assert (guild.id, 999991) not in await db.voice.get_active_voice_sessions()
    async with db.pool.acquire() as conn:
        vs_rows = await conn.fetch("SELECT channel_id FROM voice_sessions WHERE user_id = $1", 999991)
    assert len(vs_rows) == 1 and vs_rows[0]["channel_id"] == refs["voice1"].id


async def test_presence_waits_for_startup_reconciliation_before_first_status(e2e_env, monkeypatch):
    bot, guild, _db, _refs = e2e_env
    alice = guild.add_member(111, "alice")
    guild.add_role(6010, "WoW", position=2)
    alice.activities = [SimpleNamespace(type=discord.ActivityType.playing, name="World of Warcraft")]

    bot.startup_reconciled = asyncio.Event()
    events_cog = EventsCog(bot)
    bot.cogs["EventsCog"] = events_cog

    monkeypatch.setattr(Config, "PRESENCE_ROTATION", ["stats"])
    monkeypatch.setattr("iris.discord.cogs.presence.random.choice", lambda seq: "players" if "players" in seq else seq[0])
    pres_cog = PresenceCog(bot)

    async def _run_presence_boot():
        await pres_cog.before_presence_task()
        await pres_cog.presence_task.coro(pres_cog)

    waiter = asyncio.create_task(_run_presence_boot())
    await asyncio.sleep(0)
    assert not waiter.done()

    await events_cog.on_ready()
    await waiter

    assert bot.presence_history
    assert "1" in bot.presence_history[-1].name


async def test_non_transient_db_errors_drop_poisoned_batch_and_log_error(e2e_env, monkeypatch, caplog):
    bot, guild, db, refs = e2e_env
    alice = guild.add_member(111, "alice")

    async def fail_data_act(*_args, **_kwargs):
        raise asyncpg.DataError("invalid bigint value")

    async def fail_data_arch(*_args, **_kwargs):
        raise asyncpg.IntegrityConstraintViolationError("duplicate or bad constraint")

    monkeypatch.setattr(db.activity, "flush_activity_batch", fail_data_act)
    monkeypatch.setattr(db.archive, "insert_messages_batch", fail_data_arch)

    bot.activity_tracker.buffer.enabled = True
    bot.activity_tracker.buffer.enqueue_activity(
        user_id=alice.id,
        guild_id=guild.id,
        channel_id=refs["general"].id,
        now=datetime.datetime.now(datetime.UTC),
        joined_at=None,
        msg_inc=1,
        points_inc=1.0,
    )
    archive_cog = ArchiveCog(bot)
    bot.archive.pending_messages.append(
        (95501, guild.id, refs["general"].id, alice.id, alice.name, False, "bad", "", datetime.datetime.now(datetime.UTC))
    )

    with caplog.at_level(logging.ERROR, logger="ActivityBot"):
        await bot.activity_tracker.buffer.flush()
        await archive_cog.flush_pending_messages()

    assert not bot.activity_tracker.buffer.has_pending
    assert not bot.archive.pending_messages
    assert any("Dropping non-transient invalid activity batch" in r.message for r in caplog.records)
    assert any("Dropping non-transient invalid archive batch" in r.message for r in caplog.records)


async def test_reaction_roles_migration_warns_when_old_channel_uncached(e2e_env, caplog):
    bot, guild, db, refs = e2e_env
    await db.reaction_roles.save_reaction_role_message(guild.id, "panel_x", 999888777, 123456)
    svc = ReactionRolesService(bot)

    with caplog.at_level(logging.WARNING, logger="ActivityBot"):
        ok, msg = await svc._fetch_or_migrate_existing_message(guild.id, "panel_x", refs["general"], refs["general"].id)

    assert ok is True and msg is None
    assert any("previous channel 999888777" in r.message for r in caplog.records)


async def test_new_fail_fast_guards_config_role_preflight_and_voice_channel(e2e_env, monkeypatch, caplog):
    bot, guild, db, refs = e2e_env
    alice = guild.add_member(111, "alice")
    role = guild.add_role(4499, "TestRole", position=2)

    # 1. Config.validate() fails fast on invalid scoring, default_games, and hex colors.
    monkeypatch.setattr(Config, "TOKEN", "fake-token")
    monkeypatch.setattr(Config, "DATABASE_URL", "postgresql://user:pass@localhost:5432/iris")
    monkeypatch.setattr(Config, "GUILD_ID", guild.id)
    monkeypatch.setattr(Config, "STAGE_1_ROLE_ID", 1)
    monkeypatch.setattr(Config, "STAGE_2_ROLE_ID", 2)
    monkeypatch.setattr(Config, "BASIC_MEMBER_ROLE_ID", 3)

    monkeypatch.setattr(Config, "POINTS_VOICE", -1)
    assert "points_voice_per_min" in (Config.validate() or "")
    monkeypatch.setattr(Config, "POINTS_VOICE", 2)

    monkeypatch.setattr(Config, "DEFAULT_GAMES", {"WoW": ""})
    assert "default_games" in (Config.validate() or "")
    monkeypatch.setattr(Config, "DEFAULT_GAMES", {"World of Warcraft": "WoW"})

    monkeypatch.setattr(Config, "ELITE_ROLES", {"spotify": {"role_id": 1, "name": "Spoti", "color": "bad-hex"}})
    assert "elites.spotify.color" in (Config.validate() or "")
    monkeypatch.setattr(Config, "ELITE_ROLES", {})

    monkeypatch.setattr(Config, "WELCOME", {**Config.WELCOME, "card_main_color": "#12"})
    assert "welcome.card_main_color" in (Config.validate() or "")
    monkeypatch.setattr(Config, "WELCOME", {**Config.WELCOME, "card_main_color": "#ffffff"})

    monkeypatch.setattr(
        Config,
        "REACTION_ROLES",
        [{"identifier": "c_panel", "channel_id": refs["general"].id, "mode": "buttons", "color": "nope", "mappings": []}],
    )
    assert "invalid 'color'" in (Config.validate() or "")
    monkeypatch.setattr(Config, "REACTION_ROLES", [])

    # 2. safe_edit_member_roles fails fast (False + warning) when guild.me is uncached.
    monkeypatch.setattr(guild, "me", None)
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="ActivityBot"):
        assert await safe_edit_member_roles(alice, add=(role,), role_label="uncached check") is False
    assert any("guild.me not cached" in r.message for r in caplog.records)

    # 3. VoiceTracker.reconcile_guild_on_ready fails fast on corrupt DB row with channel_id=0.
    now = datetime.datetime.now(datetime.UTC)
    await db.voice.start_voice_session(alice.id, guild.id, 0, now - datetime.timedelta(minutes=5), 2.0, False, None)
    db_sessions = await db.voice.get_active_voice_sessions()
    with pytest.raises(ValueError, match="channel_id must be positive"):
        await bot.voice_tracker.reconcile_guild_on_ready(guild, [alice], db_sessions, now)


async def test_audit_fail_fast_config_keys_reaction_role_and_startup_event(e2e_env, monkeypatch, caplog):
    bot, guild, _db, refs = e2e_env

    # 1. Config.validate() fails fast on unknown role_sync/elites/logging keys and invalid enabled notifications.
    monkeypatch.setattr(Config, "TOKEN", "fake-token")
    monkeypatch.setattr(Config, "DATABASE_URL", "postgresql://user:pass@localhost:5432/iris")
    monkeypatch.setattr(Config, "GUILD_ID", guild.id)
    monkeypatch.setattr(Config, "STAGE_1_ROLE_ID", 1)
    monkeypatch.setattr(Config, "STAGE_2_ROLE_ID", 2)
    monkeypatch.setattr(Config, "BASIC_MEMBER_ROLE_ID", 3)
    monkeypatch.setattr(Config, "ELITE_ROLES", {})

    monkeypatch.setattr(Config, "ROLE_SYNC", {"stage1": {"name": "Typo"}})
    assert "Unknown roles.role_sync key" in (Config.validate() or "")
    monkeypatch.setattr(Config, "ROLE_SYNC", {})

    monkeypatch.setattr(Config, "ELITE_ROLES", {"title": "LegacyTitle"})
    assert "Unknown elites key" in (Config.validate() or "")
    monkeypatch.setattr(Config, "ELITE_ROLES", {})

    bad_logging = dict(Config.LOGGING)
    bad_logging["events"] = {**Config.LOGGING["events"], "mesage_delete": {"enabled": True, "channel_id": None}}
    monkeypatch.setattr(Config, "LOGGING", bad_logging)
    assert "Unknown logging.events key" in (Config.validate() or "")

    monkeypatch.setattr(Config, "WELCOME", {**Config.WELCOME, "enabled": True, "channel_id": 0})
    assert "welcome.channel_id must be a positive integer" in (Config.validate() or "")
    monkeypatch.setattr(
        Config,
        "WELCOME",
        {**Config.WELCOME, "channel_id": refs["welcome"].id, "fields": [{"name": "", "value": "x"}]},
    )
    assert "welcome.fields[0].name" in (Config.validate() or "")

    # 2. ReactionRolesService.resolve_mappings clears non-existent role_id so broken panels are not emitted.
    caplog.clear()
    with caplog.at_level(logging.ERROR, logger="ActivityBot"):
        resolved = ReactionRolesService.resolve_mappings(guild, [{"role_id": 99999999, "label": "Missing"}])
    assert resolved[0]["role_id"] == 0
    assert any("99999999" in r.message for r in caplog.records)

    # 3. EventsCog.on_ready does not set startup_reconciled when startup fails.
    bot.startup_reconciled = asyncio.Event()
    events_cog = EventsCog(bot)

    async def broken_franchises():
        raise RuntimeError("DB unreachable on startup")

    monkeypatch.setattr(bot.tracker, "load_franchises", broken_franchises)
    with pytest.raises(RuntimeError, match="DB unreachable on startup"):
        await events_cog.on_ready()
    assert not bot.startup_reconciled.is_set()






