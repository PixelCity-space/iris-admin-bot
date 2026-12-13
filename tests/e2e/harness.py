"""Default E2E guild and configuration fixture wiring."""

from typing import Any

import discord

from iris.config import Config
from tests.e2e.fakes import FakeGuild


def apply_default_test_config(monkeypatch, guild: FakeGuild) -> dict[str, Any]:
    """Configure deterministic IDs/thresholds matching an in-memory guild."""
    ch_general = guild.add_channel(1001, "general")
    ch_excluded = guild.add_channel(1002, "bot-spam")
    ch_admin = guild.add_channel(1003, "admin")
    ch_logs = guild.add_channel(1004, "audit-logs")
    ch_welcome = guild.add_channel(1005, "welcome")
    ch_boost = guild.add_channel(1006, "boosts")
    ch_voice1 = guild.add_channel(2001, "Voice-1", channel_type=discord.ChannelType.voice)
    ch_voice2 = guild.add_channel(2002, "Voice-2", channel_type=discord.ChannelType.voice)
    ch_afk = guild.add_channel(2003, "AFK", channel_type=discord.ChannelType.voice)
    guild.afk_channel = ch_afk

    r_s1 = guild.add_role(3001, "Stage 1", position=2)
    r_s2 = guild.add_role(3002, "Stage 2", position=2)
    r_basic = guild.add_role(3003, "Basic Member", position=2)
    r_excluded_basic = guild.add_role(3004, "Special Exempt", position=2)
    r_bot_top = guild.add_role(3090, "Iris Bot Role", position=50, permissions=discord.Permissions.all())
    guild.me = guild.add_member(9999, "Iris", bot=True, roles=[guild.default_role, r_bot_top])

    monkeypatch.setattr(Config, "GUILD_ID", guild.id)
    monkeypatch.setattr(Config, "ADMIN_CHANNEL_ID", ch_admin.id)
    monkeypatch.setattr(Config, "AFK_CHANNEL_ID", ch_afk.id)
    monkeypatch.setattr(Config, "EXCLUDED_CHANNELS", [ch_excluded.id])
    monkeypatch.setattr(Config, "STAGE_1_ROLE_ID", r_s1.id)
    monkeypatch.setattr(Config, "STAGE_2_ROLE_ID", r_s2.id)
    monkeypatch.setattr(Config, "ELITE_EXCLUDE_ROLE_ID", r_s1.id)
    monkeypatch.setattr(Config, "BASIC_MEMBER_ROLE_ID", r_basic.id)
    monkeypatch.setattr(Config, "ROLE_SYNC", {})
    monkeypatch.setattr(Config, "BASIC_MEMBER_EXCLUDED_ROLES", [r_excluded_basic.id])
    monkeypatch.setattr(Config, "BASIC_MEMBER_THRESHOLD_MINS", 15)
    monkeypatch.setattr(Config, "STAGE_1_DAYS", 14)
    monkeypatch.setattr(Config, "STAGE_2_GRACE_DAYS", 7)
    monkeypatch.setattr(Config, "INACTIVE_GAME_DAYS", 30)
    monkeypatch.setattr(Config, "SOCIAL_STATS_DAYS", 30)
    monkeypatch.setattr(Config, "ELITE_WIN_THRESHOLD", 5)
    monkeypatch.setattr(Config, "VARIETY_MIN_MINUTES", 30)
    monkeypatch.setattr(Config, "GAME_ROLE_PREFIX", "")
    monkeypatch.setattr(Config, "DEFAULT_GAMES", {"World of Warcraft": "WoW", "Dota": "Dota2", "Stellaris": "Stellaris"})
    monkeypatch.setattr(Config, "USER_MAPPING", {})
    monkeypatch.setattr(Config, "LEADERBOARD_LIMIT", 10)
    monkeypatch.setattr(Config, "REPORT_LOG_LIMIT", 300)

    def _safe_update_elite_roles(updates: dict[str, int]) -> bool:
        for key, role_id in updates.items():
            if key in Config.ELITE_ROLES and isinstance(Config.ELITE_ROLES[key], dict):
                Config.ELITE_ROLES[key]["role_id"] = role_id
        return True

    def _safe_update_bot_roles(updates: dict[str, int]) -> bool:
        key_to_attr = {
            "stage_1": "STAGE_1_ROLE_ID",
            "stage_2": "STAGE_2_ROLE_ID",
            "basic_member": "BASIC_MEMBER_ROLE_ID",
        }
        for key, role_id in updates.items():
            attr = key_to_attr.get(key)
            if attr:
                setattr(Config, attr, role_id)
        return True

    monkeypatch.setattr(Config, "update_elite_role_ids", _safe_update_elite_roles)
    monkeypatch.setattr(Config, "update_bot_role_ids", _safe_update_bot_roles)
    monkeypatch.setattr(Config, "WELCOME", {
        "enabled": True,
        "mode": "image",
        "channel_id": ch_welcome.id,
        "greeting": "Welcome {user.mention} to {guild.name}!",
        "card_main_text": "{user.name} joined!",
        "card_sub_text": "Member #{member_count}",
        "images": ["0c0d10"],
        "card_width": 1100,
        "card_height": 500,
    })
    monkeypatch.setattr(Config, "LEAVE", {
        "enabled": True,
        "mode": "embed",
        "channel_id": ch_welcome.id,
        "title": "Goodbye",
        "description": "{user.name} left.",
        "color": "0xED4245",
        "images": ["0c0d10"],
    })
    monkeypatch.setattr(Config, "BOOST", {
        "enabled": True,
        "mode": "image",
        "channel_id": ch_boost.id,
        "greeting": "Boost by {user.mention}!",
        "card_main_text": "{user.name} boosted!",
        "card_sub_text": "Boost #{boost_count}",
        "images": ["assets/images/boost_bg.png"],
        "card_width": 1100,
        "card_height": 500,
    })
    monkeypatch.setattr(Config, "LOGGING", {
        "enabled": True,
        "global_channel_id": ch_logs.id,
        "log_self": False,
        "log_bots": False,
        "archive": {
            "enabled": True,
            "retention_days": 30,
            "historical_sync": {"enabled": True, "delay_seconds": 10, "batch_size": 100},
        },
        "events": {
            k: {"enabled": True, "channel_id": None}
            for k in (
                "message_delete", "message_edit", "member_join", "member_leave",
                "member_ban", "member_unban", "member_update",
                "role_create", "role_delete", "role_update",
                "emoji_create", "emoji_delete", "emoji_update",
                "channel_create", "channel_delete", "channel_update",
                "voice_join", "voice_leave", "voice_switch", "command_logs",
            )
        },
    })

    return {
        "general": ch_general,
        "excluded": ch_excluded,
        "admin": ch_admin,
        "logs": ch_logs,
        "welcome": ch_welcome,
        "boost": ch_boost,
        "voice1": ch_voice1,
        "voice2": ch_voice2,
        "afk": ch_afk,
        "r_s1": r_s1,
        "r_s2": r_s2,
        "r_basic": r_basic,
        "r_exempt": r_excluded_basic,
        "r_bot_top": r_bot_top,
    }
