"""Wave 8 Adversarial E2E Scenarios (20 - 44): Archive, Logging, Panels, Notifications, Ops & Overlaps."""

import asyncio
import datetime
import io
import json
import shutil
from types import SimpleNamespace

import asyncpg
import discord
from discord.ext import commands
from PIL import Image

from iris.bot import IrisBot
from iris.config import Config, Messages
from iris.config.store import persist_bot_role_ids, persist_elite_role_ids, read_config_json
from iris.discord.cogs.admin import AdminCog
from iris.discord.cogs.analytics import AnalyticsCog
from iris.discord.cogs.archive import ArchiveCog
from iris.discord.cogs.boost import BoostCog
from iris.discord.cogs.events import EventsCog
from iris.discord.cogs.export import ExportCog
from iris.discord.cogs.logging import LoggingCog
from iris.discord.cogs.reaction_roles import ReactionRolesCog
from iris.services import card_assets
from iris.services.archive_sync import HistoricalArchiveSync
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


def _make_png_bytes(color=(40, 140, 220, 255), size=(64, 64)) -> bytes:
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
# Feature 5: Message archive resilience and historical backfill concurrency (20 - 22)
# ---------------------------------------------------------------------------


async def test_w8_20_historical_sync_paginates_3_batches_while_newer_archived_msg_deleted(e2e_env, monkeypatch):
    bot, guild, db, refs = e2e_env
    alice = guild.add_member(111, "alice")
    for mid in range(8101, 8113):  # 12 messages
        refs["general"].messages.append(FakeMessage(mid, refs["general"], alice, content=f"hist {mid}"))
    for ch in guild.text_channels:
        if ch.id != refs["general"].id:
            await db.archive.update_sync_state(guild.id, ch.id, None, True)

    monkeypatch.setattr(Config, "LOGGING", {
        **Config.LOGGING,
        "archive": {"enabled": True, "retention_days": 30, "historical_sync": {"enabled": True, "delay_seconds": 5, "batch_size": 5}},
    })
    sync = HistoricalArchiveSync(bot)
    log_cog = LoggingCog(bot)

    await sync.run_tick()  # 8112..8108 -> oldest=8108
    # Delete 8110 from Discord channel after tick 1; archive still holds it.
    refs["general"].messages = [m for m in refs["general"].messages if m.id != 8110]
    await log_cog.on_raw_message_delete(SimpleNamespace(guild_id=guild.id, channel_id=refs["general"].id, message_id=8110, cached_message=None))
    assert len(refs["logs"].messages) == 1
    assert "hist 8110" in "\n".join(_log_card_texts(refs["logs"].messages[0]))

    await sync.run_tick()  # 8107..8103
    await sync.run_tick()  # 8102..8101
    await sync.run_tick()  # empty -> completed
    state = (await db.archive.get_sync_states_for_guild(guild.id))[refs["general"].id]
    assert state["is_completed"] is True
    assert await db.archive.get_message(8101) is not None


async def test_w8_21_live_archive_and_historical_sync_overlapping_same_message_id_do_not_collide(e2e_env, monkeypatch):
    bot, guild, db, refs = e2e_env
    alice = guild.add_member(111, "alice")
    live_msg = FakeMessage(8201, refs["general"], alice, content="simultaneous message")
    refs["general"].messages.append(live_msg)
    for ch in guild.text_channels:
        if ch.id != refs["general"].id:
            await db.archive.update_sync_state(guild.id, ch.id, None, True)

    monkeypatch.setattr(Config, "LOGGING", {
        **Config.LOGGING,
        "archive": {"enabled": True, "retention_days": 30, "historical_sync": {"enabled": True, "delay_seconds": 5, "batch_size": 50}},
    })
    archive_cog = ArchiveCog(bot)
    bot.archive.buffering_enabled = True
    try:
        await archive_cog.on_message(live_msg)
        await archive_cog.historical_sync.run_tick()
        await bot.archive.flush()
        stored = await db.archive.get_message(live_msg.id)
        assert stored is not None and stored["content"] == "simultaneous message"
    finally:
        bot.archive.buffering_enabled = False


async def test_w8_22_non_transient_db_error_drops_poisoned_batch_so_subsequent_batches_flush(e2e_env, monkeypatch):
    bot, guild, db, refs = e2e_env
    alice = guild.add_member(111, "alice")
    archive_cog = ArchiveCog(bot)
    bot.archive.buffering_enabled = True
    try:
        for i in range(5):
            await archive_cog.on_message(FakeMessage(8250 + i, refs["general"], alice, content=f"poison {i}"))

        orig_insert_batch = db.archive.insert_messages_batch
        fail_once = {"flag": True}

        async def flaky_insert_batch(records):
            if fail_once["flag"]:
                fail_once["flag"] = False
                raise asyncpg.DataError("invalid byte sequence for encoding UTF8: 0x00")
            return await orig_insert_batch(records)

        monkeypatch.setattr(db.archive, "insert_messages_batch", flaky_insert_batch)
        await bot.archive.flush()
        assert not bot.archive.has_pending

        await archive_cog.on_message(FakeMessage(8299, refs["general"], alice, content="valid after drop"))
        await bot.archive.flush()
        stored = await db.archive.get_message(8299)
        assert stored is not None and stored["content"] == "valid after drop"
    finally:
        bot.archive.buffering_enabled = False


# ---------------------------------------------------------------------------
# Feature 6: Real-time audit log completeness and formatting safety (23 - 27)
# ---------------------------------------------------------------------------


async def test_w8_23_uncached_2500_char_thread_delete_stays_within_v2_budget(e2e_env):
    bot, guild, db, refs = e2e_env
    alice = guild.add_member(111, "alice")
    thread_id = 83099
    long_content = "T" * 2500
    atts = "\n".join(f"https://cdn.example.com/att_{i}.png" for i in range(3))
    await db.archive.insert_message(8301, guild.id, thread_id, alice.id, alice.name, False, long_content, atts, datetime.datetime.now(datetime.UTC))

    log_cog = LoggingCog(bot)
    await log_cog.on_raw_message_delete(SimpleNamespace(guild_id=guild.id, channel_id=thread_id, message_id=8301, cached_message=None))
    assert len(refs["logs"].messages) == 1
    texts = _log_card_texts(refs["logs"].messages[0])
    assert f"<#{thread_id}>" in "\n".join(texts)
    assert sum(len(t) for t in texts) <= _MAX_TOTAL_TEXT_CHARS


async def test_w8_24_role_mentionable_only_toggle_does_not_emit_hollow_card(e2e_env):
    bot, guild, _db, refs = e2e_env
    before_role = guild.add_role(3555, "Pingable", color=0x112233)
    after_role = SimpleNamespace(
        id=before_role.id,
        name=before_role.name,
        color=before_role.color,
        hoist=before_role.hoist,
        mentionable=True,
        mention=before_role.mention,
        guild=guild,
    )

    log_cog = LoggingCog(bot)
    await log_cog.on_guild_role_update(before_role, after_role)

    if refs["logs"].messages:
        body_blocks = _log_card_body_blocks(refs["logs"].messages[0])
        assert len(body_blocks) > 0, (
            "LoggingCog emitted a hollow role_update card with zero body change fields on mentionable toggle"
        )


async def test_w8_25_bulk_15_emoji_upload_queries_audit_logs_once_with_sufficient_limit(e2e_env, monkeypatch):
    bot, guild, _db, refs = e2e_env
    mod = guild.add_member(555, "emoji_mod")
    new_emojis = [_FakeEmoji(9000 + i, f"em_{i}") for i in range(15)]
    now = datetime.datetime.now(datetime.UTC)
    guild.audit_entries = [
        SimpleNamespace(action=discord.AuditLogAction.emoji_create, target=SimpleNamespace(id=e.id), user=mod, created_at=now)
        for e in new_emojis
    ]

    seen_limits = []
    orig_audit = guild.audit_logs

    def spy_audit(*, action=None, limit=5):
        seen_limits.append(limit)
        return orig_audit(action=action, limit=limit)

    monkeypatch.setattr(guild, "audit_logs", spy_audit)
    log_cog = LoggingCog(bot)
    await log_cog.on_guild_emojis_update(guild, [], new_emojis)

    assert len(seen_limits) == 1 and seen_limits[0] >= 20
    assert len(refs["logs"].messages) == 15


async def test_w8_26_command_completion_handles_no_options_and_nested_subcommand_options(e2e_env):
    bot, guild, _db, refs = e2e_env
    alice = guild.add_member(111, "alice")
    log_cog = LoggingCog(bot)

    inter_me = FakeInteraction(guild, alice, channel=refs["general"], data={})
    await log_cog.on_app_command_completion(inter_me, SimpleNamespace(qualified_name="me"))
    assert len(refs["logs"].messages) == 1
    assert "Options" not in "\n".join(_log_card_body_blocks(refs["logs"].messages[0]))

    inter_sub = FakeInteraction(
        guild,
        alice,
        channel=refs["general"],
        data={"options": [{"name": "sub", "type": 1, "options": [{"name": "target", "value": "123"}]}]},
    )
    await log_cog.on_app_command_completion(inter_sub, SimpleNamespace(qualified_name="admin sub"))
    assert len(refs["logs"].messages) == 2
    sub_body = "\n".join(_log_card_body_blocks(refs["logs"].messages[1]))
    assert "`sub`: `None`" not in sub_body, f"Subcommand option without value leaked 'None' into audit card: {sub_body}"


async def test_w8_27_bulk_purge_filters_bot_messages_when_log_bots_false(e2e_env):
    bot, guild, _db, refs = e2e_env
    alice = guild.add_member(111, "alice")
    other_bot = guild.add_member(888, "helper_bot", bot=True)
    cached = [
        *[FakeMessage(8400 + i, refs["general"], alice, content=f"user msg {i}") for i in range(7)],
        *[FakeMessage(8410 + i, refs["general"], other_bot, content=f"bot msg {i}") for i in range(3)],
    ]

    log_cog = LoggingCog(bot)
    payload = SimpleNamespace(
        guild_id=guild.id,
        channel_id=refs["general"].id,
        message_ids={m.id for m in cached},
        cached_messages=cached,
    )
    await log_cog.on_raw_bulk_message_delete(payload)
    assert len(refs["logs"].messages) == 1
    card_txt = "\n".join(_log_card_texts(refs["logs"].messages[0]))
    assert "7" in card_txt
    assert "helper_bot" not in card_txt


# ---------------------------------------------------------------------------
# Feature 7: Reaction and button role panel operations (28 - 32)
# ---------------------------------------------------------------------------


async def test_w8_28_two_button_panels_in_same_channel_route_without_collision(e2e_env, monkeypatch):
    bot, guild, _db, refs = e2e_env
    r_a = guild.add_role(4601, "RoleA")
    r_b = guild.add_role(4602, "RoleB")
    alice = guild.add_member(111, "alice")
    bob = guild.add_member(222, "bob")

    monkeypatch.setattr(Config, "REACTION_ROLES", [
        {"identifier": "panel_a", "channel_id": refs["general"].id, "mode": "buttons", "mappings": [{"role_id": r_a.id, "label": "A"}]},
        {"identifier": "panel_b", "channel_id": refs["general"].id, "mode": "buttons", "mappings": [{"role_id": r_b.id, "label": "B"}]},
    ])
    cog = ReactionRolesCog(bot)
    await cog.service.init_panels()
    assert len(refs["general"].messages) == 2

    await cog.on_interaction(FakeInteraction(guild, alice, interaction_type=discord.InteractionType.component, data={"custom_id": f"rr_btn:{r_a.id}"}))
    await cog.on_interaction(FakeInteraction(guild, bob, interaction_type=discord.InteractionType.component, data={"custom_id": f"rr_btn:{r_b.id}"}))
    assert r_a in alice.roles and r_b not in alice.roles
    assert r_b in bob.roles and r_a not in bob.roles


async def test_w8_29_reaction_panel_still_caches_message_when_add_reaction_is_forbidden(e2e_env, monkeypatch):
    bot, guild, _db, refs = e2e_env
    r_a = guild.add_role(4603, "ManualReact")
    alice = guild.add_member(111, "alice")

    monkeypatch.setattr(Config, "REACTION_ROLES", [
        {"identifier": "react_perm_test", "channel_id": refs["general"].id, "mode": "reactions", "mappings": [{"role_id": r_a.id, "label": "MR", "emoji": "⭐"}]},
    ])

    orig_send = refs["general"].send

    async def send_with_forbidden_react(*args, **kwargs):
        msg = await orig_send(*args, **kwargs)

        async def no_react(_emoji):
            raise _forbidden("Missing add_reactions")

        monkeypatch.setattr(msg, "add_reaction", no_react)
        return msg

    monkeypatch.setattr(refs["general"], "send", send_with_forbidden_react)
    cog = ReactionRolesCog(bot)
    await cog.service.init_panels()
    panel_msg = refs["general"].messages[0]
    assert (guild.id, panel_msg.id) in cog.service.reaction_message_cache

    await cog.on_raw_reaction_add(
        SimpleNamespace(guild_id=guild.id, channel_id=refs["general"].id, message_id=panel_msg.id, user_id=alice.id, member=alice, emoji=discord.PartialEmoji(name="⭐"))
    )
    assert r_a in alice.roles


async def test_w8_30_button_click_after_mod_removed_role_re_adds_cleanly(e2e_env):
    bot, guild, _db, refs = e2e_env
    role = guild.add_role(4604, "News")
    alice = guild.add_member(111, "alice", roles=[guild.default_role, role])
    await alice.remove_roles(role)

    cog = ReactionRolesCog(bot)
    inter = FakeInteraction(guild, alice, interaction_type=discord.InteractionType.component, data={"custom_id": f"rr_btn:{role.id}"})
    await cog.on_interaction(inter)

    assert role in alice.roles
    assert inter.replies[0]["content"] == Messages.RR_ROLE_ADDED.format(role=role.name)


async def test_w8_31_malformed_button_custom_id_sends_ephemeral_error_without_crash(e2e_env):
    bot, guild, _db, _refs = e2e_env
    alice = guild.add_member(111, "alice")
    cog = ReactionRolesCog(bot)

    inter = FakeInteraction(guild, alice, interaction_type=discord.InteractionType.component, data={"custom_id": "rr_btn:invalid_id"})
    await cog.on_interaction(inter)

    assert len(inter.replies) == 1
    assert inter.replies[0]["ephemeral"] is True
    assert inter.replies[0]["content"] == Messages.RR_ERROR_GENERIC


async def test_w8_32_reaction_panel_description_and_thumbnail_update_edits_in_place(e2e_env, monkeypatch):
    bot, guild, db, refs = e2e_env
    r_a = guild.add_role(4605, "Gamer")
    panel_cfg = {
        "identifier": "edit_desc_panel",
        "channel_id": refs["general"].id,
        "mode": "reactions",
        "title": "Pick Roles",
        "description": "Original description",
        "mappings": [{"role_id": r_a.id, "label": "Gamer", "emoji": "🎮"}],
    }
    monkeypatch.setattr(Config, "REACTION_ROLES", [panel_cfg])
    cog1 = ReactionRolesCog(bot)
    await cog1.service.init_panels()
    msg = refs["general"].messages[0]
    assert len(msg.reactions_added) == 1

    monkeypatch.setattr(Config, "REACTION_ROLES", [{
        **panel_cfg,
        "description": "Updated description",
        "thumbnail": "https://cdn.example.com/thumb.png",
    }])
    cog2 = ReactionRolesCog(bot)
    await cog2.service.init_panels()

    assert len(refs["general"].messages) == 1
    assert len(msg.edited_history) == 1
    assert len(msg.reactions_added) == 1


# ---------------------------------------------------------------------------
# Feature 8: Boost, welcome, and leave notification edge cases (33 - 35)
# ---------------------------------------------------------------------------


async def test_w8_33_disabled_boost_skips_then_reenabled_boost_delivers(e2e_env, monkeypatch):
    bot, guild, _db, refs = e2e_env
    alice = guild.add_member(111, "alice")
    bob = guild.add_member(222, "bob")
    png_bytes = _make_png_bytes()

    async def fake_fetch(url, session=None, use_cache=True):
        return png_bytes

    monkeypatch.setattr(card_assets, "fetch_image", fake_fetch)
    boost_cog = BoostCog(bot)

    monkeypatch.setattr(Config, "BOOST", {**Config.BOOST, "enabled": False})
    before_a = SimpleNamespace(bot=False, premium_since=None)
    alice.premium_since = datetime.datetime.now(datetime.UTC)
    await boost_cog.on_member_update(before_a, alice)
    await boost_cog.on_message(FakeMessage(8501, refs["general"], alice, msg_type=discord.MessageType.premium_guild_subscription))
    assert len(refs["boost"].messages) == 0

    monkeypatch.setattr(Config, "BOOST", {**Config.BOOST, "enabled": True})
    before_b = SimpleNamespace(bot=False, premium_since=None)
    bob.premium_since = datetime.datetime.now(datetime.UTC)
    await boost_cog.on_member_update(before_b, bob)
    assert len(refs["boost"].messages) == 1


async def test_w8_34_embed_leave_skips_hex_image_and_formats_boost_placeholders(e2e_env, monkeypatch):
    bot, guild, _db, refs = e2e_env
    guild.premium_subscription_count = 7
    guild.premium_tier = 2
    alice = guild.add_member(111, "alice")

    monkeypatch.setattr(Config, "LEAVE", {
        **Config.LEAVE,
        "mode": "embed",
        "images": ["0c0d10"],
        "description": "{user.name} left ({boost_count} boosts, Tier {boost_tier})",
    })
    events_cog = EventsCog(bot)
    await events_cog.on_member_remove(alice)

    assert len(refs["welcome"].messages) == 1
    embed = refs["welcome"].messages[0].embeds[0]
    assert "7 boosts, Tier 2" in (embed.description or "")
    assert embed.image.url is None


async def test_w8_35_missing_attach_files_with_empty_greeting_falls_back_to_mention(e2e_env, monkeypatch):
    bot, guild, _db, refs = e2e_env
    charlie = guild.add_member(333, "charlie")
    refs["welcome"].bot_permissions = discord.Permissions(send_messages=True, attach_files=False)
    monkeypatch.setattr(Config, "WELCOME", {**Config.WELCOME, "mode": "image", "greeting": ""})

    png_bytes = _make_png_bytes()

    async def fake_fetch(url, session=None, use_cache=True):
        return png_bytes

    monkeypatch.setattr(card_assets, "fetch_image", fake_fetch)
    events_cog = EventsCog(bot)
    await events_cog.on_member_join(charlie)

    assert len(refs["welcome"].messages) == 1
    assert refs["welcome"].messages[0].content == charlie.mention


# ---------------------------------------------------------------------------
# Feature 9: Export, analytics, admin commands, and config persistence (36 - 42)
# ---------------------------------------------------------------------------


async def test_w8_36_export_preserves_unicode_and_rejects_invalid_section_or_days(e2e_env):
    bot, guild, _db, _refs = e2e_env
    guild.name = "PixelCity • Közösség 🌸"
    guild.add_role(4701, "Játékos 🎮")

    export_cog = ExportCog(bot)
    payload, json_text = await export_cog.exporter.build_export_with_json(guild, section="server")
    assert "PixelCity • Közösség 🌸" in json_text
    assert "Játékos 🎮" in json_text
    assert payload["meta"]["guild"]["name"] == "PixelCity • Közösség 🌸"

    for bad_kw in [{"section": "invalid", "days": 30}, {"section": "server", "days": 0}]:
        try:
            await export_cog.exporter.build_export(guild, **bad_kw)
            raise AssertionError(f"Expected ValueError for {bad_kw}")
        except ValueError:
            pass


async def test_w8_37_logs_export_honors_report_log_limit_and_summary_counts(e2e_env, monkeypatch):
    bot, guild, db, _refs = e2e_env
    monkeypatch.setattr(Config, "REPORT_LOG_LIMIT", 2)
    for i in range(10):
        await db.history.log_membership_event(100 + i, guild.id, "JOIN")
        await db.history.log_role(100 + i, guild.id, f"Role_{i}", "ADDED")

    export_cog = ExportCog(bot)
    payload = await export_cog.exporter.build_export(guild, section="logs", days=30)
    assert len(payload["logs"]["membership"]) == 2
    assert len(payload["logs"]["game_roles"]) == 2
    assert payload["meta"]["summary"]["membership_logs"] == 2
    assert payload["meta"]["summary"]["game_role_logs"] == 2


async def test_w8_38_peak_single_hour_and_text_channels_skip_synthetic_channel_zero(e2e_env, monkeypatch):
    bot, guild, db, _refs = e2e_env
    alice = guild.add_member(111, "alice")
    mon_14 = datetime.datetime(2026, 6, 1, 14, 0, tzinfo=datetime.UTC)
    monkeypatch.setattr("iris.db.repositories.analytics.utc_now", lambda: mon_14 + datetime.timedelta(hours=1))
    monkeypatch.setattr("iris.db.repositories.analytics.utc_today", lambda: mon_14.date())
    monkeypatch.setattr("iris.db.repositories.activity.utc_now", lambda: mon_14)
    monkeypatch.setattr("iris.db.repositories.activity.utc_today", lambda: mon_14.date())

    await db.archive.insert_message(8601, guild.id, 1001, alice.id, alice.name, False, "spike", "", mon_14)
    await db.activity.add_spotify_minutes(alice.id, guild.id, 50.0)  # channel_id = 0 in daily_stats

    cog = AnalyticsCog(bot)
    inter_peak = FakeInteraction(guild, alice)
    await cog.server_analysis.callback(cog, inter_peak, type="peak", timeframe="7")
    assert inter_peak.replies[0]["file"] is not None

    inter_text = FakeInteraction(guild, alice)
    await cog.server_analysis.callback(cog, inter_text, type="text_channels", timeframe="7")
    assert inter_text.replies[0]["content"] == Messages.LB_EMPTY


async def test_w8_39_analytics_cog_handles_unknown_chart_type_cleanly(e2e_env):
    bot, guild, _db, _refs = e2e_env
    alice = guild.add_member(111, "alice")
    cog = AnalyticsCog(bot)

    inter = FakeInteraction(guild, alice)
    await cog.server_analysis.callback(cog, inter, type="legacy_chart", timeframe="7")
    assert len(inter.replies) == 1
    assert inter.replies[0]["ephemeral"] is True
    assert "legacy_chart" in inter.replies[0]["content"]


async def test_w8_40_prefix_sync_rejects_typo_mode_instead_of_silently_syncing_guild(e2e_env):
    bot, guild, _db, refs = e2e_env
    owner = guild.get_member(1) or guild.add_member(1, "owner")
    admin_cog = AdminCog(bot)

    sent = []

    async def fake_send(msg):
        sent.append(msg)

    ctx = SimpleNamespace(bot=bot, command=admin_cog.sync_prefix, author=owner, guild=guild, channel=refs["admin"], send=fake_send)
    try:
        await admin_cog.sync_prefix.callback(admin_cog, ctx, "globl")
    except ValueError:
        assert bot.tree.synced_calls == []
        return
    assert bot.tree.synced_calls == [], (
        f"Typo '!sync_iris globl' silently synced guild commands instead of rejecting unknown mode: {bot.tree.synced_calls}"
    )


async def test_w8_41_persist_role_ids_roundtrip_preserves_unrelated_settings(tmp_path):
    shutil.copytree(Config.CONFIG_DIR, tmp_path, dirs_exist_ok=True)
    bot_before = read_config_json(str(tmp_path), "bot.json")
    bot_before["ui"]["prefix"] = "?"
    bot_before["channels"]["excluded"] = [12345]
    (tmp_path / "bot.json").write_text(json.dumps(bot_before, ensure_ascii=False), encoding="utf-8")

    elites_before = read_config_json(str(tmp_path), "elites.json")
    elites_before["spotify"]["color"] = "0x111111"
    (tmp_path / "elites.json").write_text(json.dumps(elites_before, ensure_ascii=False), encoding="utf-8")

    fake_cfg = SimpleNamespace(CONFIG_DIR=str(tmp_path), STAGE_1_ROLE_ID=0, STAGE_2_ROLE_ID=0, BASIC_MEMBER_ROLE_ID=0, ELITE_ROLES={})
    assert persist_bot_role_ids(fake_cfg, {"stage_1": 9101, "basic_member": 9103}) is True
    assert persist_elite_role_ids(fake_cfg, {"spotify": 9201}) is True

    bot_after = read_config_json(str(tmp_path), "bot.json")
    elites_after = read_config_json(str(tmp_path), "elites.json")
    assert bot_after["roles"]["stage_1_id"] == 9101
    assert bot_after["roles"]["basic_member_role_id"] == 9103
    assert bot_after["ui"]["prefix"] == "?"
    assert bot_after["channels"]["excluded"] == [12345]
    assert elites_after["spotify"]["role_id"] == 9201
    assert elites_after["spotify"]["color"] == "0x111111"


async def test_w8_42_bot_close_still_flushes_archive_and_closes_resources_when_activity_flush_fails(e2e_env, monkeypatch):
    bot, guild, db, refs = e2e_env
    alice = guild.add_member(111, "alice")
    bot.activity_tracker.buffer.enabled = True
    bot.archive.buffering_enabled = True
    try:
        events_cog = EventsCog(bot)
        archive_cog = ArchiveCog(bot)
        msg = FakeMessage(8701, refs["general"], alice, content="shutdown test")
        await events_cog.on_message(msg)
        await archive_cog.on_message(msg)

        async def fail_activity_flush():
            raise RuntimeError("activity flush boom")

        monkeypatch.setattr(bot.activity_tracker.buffer, "flush", fail_activity_flush)

        closed = {"http": False, "db": False}

        class _FakeHTTP:
            closed = False

            async def close(self):
                closed["http"] = True
                self.closed = True

        real_bot = IrisBot.__new__(IrisBot)
        real_bot.db = db
        real_bot.activity_tracker = bot.activity_tracker
        real_bot.archive = bot.archive
        monkeypatch.setattr(real_bot, "http_session", _FakeHTTP(), raising=False)
        monkeypatch.setattr(commands.Bot, "close", lambda _self: asyncio.sleep(0))
        orig_db_close = db.close

        async def spy_db_close():
            closed["db"] = True

        monkeypatch.setattr(db, "close", spy_db_close)
        await real_bot.close()
        monkeypatch.setattr(db, "close", orig_db_close)

        assert closed["http"] is True and closed["db"] is True
        assert await db.archive.get_message(8701) is not None
    finally:
        bot.activity_tracker.buffer.enabled = False
        bot.archive.buffering_enabled = False


# ---------------------------------------------------------------------------
# Feature 10: Multi-party voice overlaps and clock-skew voice safety (43 - 44)
# ---------------------------------------------------------------------------


async def test_w8_43_multi_room_voice_hopping_isolates_per_room_overlaps(e2e_env, monkeypatch):
    bot, guild, db, refs = e2e_env
    alice = guild.add_member(111, "alice")
    bob = guild.add_member(222, "bob")
    carol = guild.add_member(333, "carol")
    dave = guild.add_member(444, "dave")

    t = {"now": datetime.datetime(2026, 6, 1, 12, 0, 0, tzinfo=datetime.UTC)}
    monkeypatch.setattr("iris.services.voice_tracker.utc_now", lambda: t["now"])
    monkeypatch.setattr("iris.db.repositories.voice.utc_now", lambda: t["now"])
    monkeypatch.setattr("iris.db.repositories.voice.utc_today", lambda: t["now"].date())

    cog = EventsCog(bot)
    for m in (alice, bob, carol):
        b, a = move_member_voice(m, refs["voice1"])
        await cog.on_voice_state_update(m, b, a)
    b_d, a_d = move_member_voice(dave, refs["voice2"])
    await cog.on_voice_state_update(dave, b_d, a_d)

    t["now"] += datetime.timedelta(minutes=10)
    b_a2, a_a2 = move_member_voice(alice, refs["voice2"])
    await cog.on_voice_state_update(alice, b_a2, a_a2)

    t["now"] += datetime.timedelta(minutes=8)
    b_a3, a_a3 = move_member_voice(alice, refs["voice1"])
    await cog.on_voice_state_update(alice, b_a3, a_a3)

    t["now"] += datetime.timedelta(minutes=5)
    for m in (alice, bob, carol, dave):
        b_out, a_out = move_member_voice(m, None)
        await cog.on_voice_state_update(m, b_out, a_out)

    async with db.pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT user_id2, SUM(overlap_minutes) as mins FROM voice_overlaps WHERE user_id1 = $1 AND guild_id = $2 GROUP BY user_id2",
            alice.id, guild.id,
        )
        dave_rows = await conn.fetch(
            "SELECT user_id2 FROM voice_overlaps WHERE user_id1 = $1 AND guild_id = $2",
            dave.id, guild.id,
        )
    by_partner = {r["user_id2"]: r["mins"] for r in rows}
    assert abs(by_partner[bob.id] - 15.0) < 0.05
    assert abs(by_partner[carol.id] - 15.0) < 0.05
    assert abs(by_partner[dave.id] - 8.0) < 0.05
    assert {r["user_id2"] for r in dave_rows} == {alice.id}


async def test_w8_44_clock_skew_negative_voice_duration_cleans_active_row_without_negative_stats(e2e_env):
    bot, guild, db, refs = e2e_env
    alice = guild.add_member(111, "alice")
    started_at = datetime.datetime(2026, 6, 1, 12, 5, 0, tzinfo=datetime.UTC)
    now_skewed = datetime.datetime(2026, 6, 1, 12, 0, 0, tzinfo=datetime.UTC)

    await db.voice.start_voice_session(alice.id, guild.id, refs["voice1"].id, started_at, 2.0, False, None, is_qualified=True)
    mins = await db.voice.finalize_voice_session_tx(alice.id, guild.id, refs["voice1"].id, now_skewed, 2.0, False, None, True)

    assert mins == 0.0
    assert await db.voice.get_active_voice_sessions() == {}
    assert await db.activity.get_user_data(alice.id, guild.id) is None

