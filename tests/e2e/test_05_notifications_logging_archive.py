"""E2E Scenarios 31-39: Welcome/Leave/Boost Cards, Audit Logging, and PostgreSQL Archive."""

import datetime
from types import SimpleNamespace

import discord

from iris.config import Config
from iris.discord.cogs.archive import ArchiveCog
from iris.discord.cogs.boost import BoostCog
from iris.discord.cogs.events import EventsCog
from iris.discord.cogs.logging import LoggingCog
from iris.services.card_assets import get_welcome_card
from iris.services.notifications import NotificationService
from tests.e2e.fakes import FakeMessage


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


async def test_scenario_31_member_join_records_history_and_sends_welcome_card(e2e_env):
    bot, guild, db, refs = e2e_env
    dan = guild.add_member(444, "dan", display_name="Dan")

    cog = EventsCog(bot)
    await cog.on_member_join(dan)

    logs = await db.history.get_membership_logs(guild.id, limit=10)
    assert any(r["user_id"] == dan.id and r["action"] == "JOIN" for r in logs)
    assert len(refs["welcome"].messages) == 1
    assert len(refs["welcome"].messages[0].files) == 1


async def test_scenario_32_boost_dedup_within_15s_and_allows_later_boost(e2e_env, monkeypatch):
    bot, guild, db, refs = e2e_env
    alice = guild.add_member(111, "alice")

    now_mono = {"t": 1000.0}
    monkeypatch.setattr("iris.discord.cogs.boost.time.monotonic", lambda: now_mono["t"])

    cog = BoostCog(bot)
    before = SimpleNamespace(id=alice.id, bot=False, guild=guild, premium_since=None)
    alice.premium_since = datetime.datetime.now(datetime.UTC)
    await cog.on_member_update(before, alice)

    # Secondary Discord system message 1s later -> deduped.
    now_mono["t"] = 1001.0
    sys_msg = FakeMessage(
        501,
        refs["general"],
        alice,
        msg_type=discord.MessageType.premium_guild_subscription,
    )
    await cog.on_message(sys_msg)
    assert len(refs["boost"].messages) == 1
    assert len(refs["boost"].messages[0].files) == 1

    # Second boost >15s later -> triggers second card.
    now_mono["t"] = 1020.0
    await cog.on_message(sys_msg)
    assert len(refs["boost"].messages) == 2


async def test_scenario_33_corrupt_avatar_and_long_username_render_without_crash(e2e_env, monkeypatch):
    async def bad_fetch(url, session=None):
        return b"not-a-valid-png-header"

    monkeypatch.setattr("iris.services.card_assets.fetch_image", bad_fetch)

    buf = await get_welcome_card(
        avatar_url="https://cdn.example.com/broken.png",
        main_text="A_Very_Long_Display_Name_That_Must_Scale_Down_And_Truncate_Safely",
        sub_text="Subtitle text",
        bg_urls=["0c0d10"],
        style_config={"card_width": 600, "card_height": 400, "font_size_main": 40},
    )
    data = buf.getvalue()
    assert data[:8] == b"\x89PNG\r\n\x1a\n"


async def test_scenario_34_missing_attach_and_send_permissions_degrades_safely(e2e_env):
    bot, guild, db, refs = e2e_env
    dan = guild.add_member(444, "dan")

    # Case 1: attach_files missing, send_messages allowed -> fallback plain text works!
    refs["welcome"].bot_permissions = discord.Permissions(view_channel=True, send_messages=True, attach_files=False)
    await NotificationService.send_notification(dan, Config.WELCOME)
    assert len(refs["welcome"].messages) == 1
    assert refs["welcome"].messages[0].files == []

    # Case 2: send_messages ALSO missing -> secondary Forbidden is caught cleanly!
    refs["welcome"].bot_permissions = discord.Permissions(view_channel=True, send_messages=False, attach_files=False)
    await NotificationService.send_notification(dan, Config.WELCOME)


async def test_scenario_35_uncached_delete_recovers_from_archive_and_ignores_bots(e2e_env):
    bot, guild, db, refs = e2e_env
    alice = guild.add_member(111, "alice")
    other_bot = guild.add_member(888, "other_bot", bot=True)

    await db.archive.insert_message(
        7001, guild.id, refs["general"].id, alice.id, alice.name, False, "secret text", "https://img/a.png",
        datetime.datetime.now(datetime.UTC),
    )

    archive_cog = ArchiveCog(bot)
    bot_msg = FakeMessage(7002, refs["general"], other_bot, content="bot output")
    await archive_cog.on_message(bot_msg)
    assert await db.archive.get_message(7002) is None  # Respects log_bots: false

    log_cog = LoggingCog(bot)
    await log_cog.on_raw_message_delete(
        SimpleNamespace(guild_id=guild.id, channel_id=refs["general"].id, message_id=7001, cached_message=None)
    )
    assert len(refs["logs"].messages) == 1
    card_text = " ".join(_log_card_texts(refs["logs"].messages[0]))
    assert "secret text" in card_text and "https://img/a.png" in card_text


async def test_scenario_36_cached_image_only_delete_preserves_attachment_urls(e2e_env):
    bot, guild, db, refs = e2e_env
    alice = guild.add_member(111, "alice")
    att = SimpleNamespace(url="https://cdn.example.com/photo.png")
    cached_msg = FakeMessage(7010, refs["general"], alice, content="", attachments=[att])

    log_cog = LoggingCog(bot)
    await log_cog.on_raw_message_delete(
        SimpleNamespace(guild_id=guild.id, channel_id=refs["general"].id, message_id=7010, cached_message=cached_msg)
    )
    assert len(refs["logs"].messages) == 1
    assert any("photo.png" in t for t in _log_card_texts(refs["logs"].messages[0]))


async def test_scenario_37_uncached_edit_to_empty_text_updates_archive_and_logs(e2e_env):
    bot, guild, db, refs = e2e_env
    alice = guild.add_member(111, "alice")
    await db.archive.insert_message(
        7020, guild.id, refs["general"].id, alice.id, alice.name, False, "hello world", "https://img/pic.png",
        datetime.datetime.now(datetime.UTC),
    )

    archive_cog = ArchiveCog(bot)
    bot.cogs["ArchiveCog"] = archive_cog
    log_cog = LoggingCog(bot)
    edit_payload = SimpleNamespace(
        guild_id=guild.id,
        channel_id=refs["general"].id,
        message_id=7020,
        cached_message=None,
        data={"content": "", "author": {"id": str(alice.id), "bot": False}},
    )
    await archive_cog.on_raw_message_edit(edit_payload)
    await log_cog.on_raw_message_edit(edit_payload)
    assert len(refs["logs"].messages) == 1
    updated = await db.archive.get_message(7020)
    assert updated["content"] == ""


async def test_scenario_38_audit_log_lookup_rejects_stale_entries(e2e_env):
    bot, guild, db, refs = e2e_env
    mod_old = guild.add_member(777, "old_mod")
    role_a = guild.add_role(5010, "RoleA", position=2)

    stale_ts = datetime.datetime.now(datetime.UTC) - datetime.timedelta(minutes=5)
    guild.audit_entries.append(
        SimpleNamespace(
            action=discord.AuditLogAction.role_update,
            target=SimpleNamespace(id=role_a.id),
            user=mod_old,
            created_at=stale_ts,
        )
    )

    log_cog = LoggingCog(bot)
    found = await log_cog.get_audit_log_user(guild, discord.AuditLogAction.role_update, role_a.id)
    assert found is None


async def test_scenario_39_historical_sync_backfills_and_prunes_retention(e2e_env):
    bot, guild, db, refs = e2e_env
    alice = guild.add_member(111, "alice")

    # Populate 250 real messages into #general (oldest id 1001..1250).
    base_ts = datetime.datetime.now(datetime.UTC)
    for idx in range(250):
        created = base_ts - datetime.timedelta(days=40 if idx < 50 else 1)
        refs["general"].messages.append(
            FakeMessage(10000 + idx, refs["general"], alice, content=f"msg {idx}", created_at=created)
        )

    # Mark all other text channels done so the loop targets #general directly.
    archive_cog = ArchiveCog(bot)
    for ch in guild.text_channels:
        if ch.id != refs["general"].id:
            await db.archive.update_sync_state(guild.id, ch.id, None, True)

    # Cycle 1: 100 newest, Cycle 2: next 100, Cycle 3: final 50, Cycle 4: empty -> completed!
    for _ in range(4):
        await archive_cog.historical_sync_loop.coro(archive_cog)

    states = await db.archive.get_sync_states_for_guild(guild.id)
    assert states[refs["general"].id]["is_completed"] is True
    async with db.pool.acquire() as conn:
        total = await conn.fetchval("SELECT COUNT(*) FROM messages WHERE channel_id = $1", refs["general"].id)
    assert total == 250

    await archive_cog.prune_archive_loop.coro(archive_cog)
    async with db.pool.acquire() as conn:
        remaining = await conn.fetchval("SELECT COUNT(*) FROM messages WHERE channel_id = $1", refs["general"].id)
    assert remaining == 200  # 50 messages older than retention_days=30 were pruned.

