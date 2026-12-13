"""Unit tests for iris.services.activity and iris.discord.checks."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest

from iris.config import Config
from iris.discord.checks import has_owner_access
from iris.services.activity import ActivityProcessor


def test_activity_processor_points_media_and_voice():
    pts = ActivityProcessor.calculate_message_points("hello world")
    assert pts == Config.POINTS_MESSAGE_BASE + 11 / Config.POINTS_MESSAGE_SCALE

    assert ActivityProcessor.contains_media("check https://youtu.be/abc123")
    assert ActivityProcessor.contains_media("https://example.com/pic.png?size=large")
    assert not ActivityProcessor.contains_media("plain text message")

    m_active = SimpleNamespace(
        id=1,
        bot=False,
        roles=[],
        activities=[SimpleNamespace(type=discord.ActivityType.playing, name="Dota 2")],
        voice=SimpleNamespace(
            channel=SimpleNamespace(id=999, members=[]),
            self_deaf=False,
            deaf=False,
            self_mute=False,
            mute=False,
            self_stream=True,
            self_video=True,
        ),
    )
    m_other = SimpleNamespace(bot=False, id=2)
    m_active.voice.channel.members = [m_active, m_other]

    tier, is_streaming, desc = ActivityProcessor.get_best_tier([m_active])
    assert is_streaming is True
    assert tier == 2 + Config.POINTS_STREAM_BONUS + Config.POINTS_VIDEO_BONUS
    assert "Dota 2" in desc
    assert ActivityProcessor.is_qualified(m_active) is True


@pytest.mark.asyncio
async def test_has_owner_access_checks_guild_owner_and_bot_owner():
    guild = SimpleNamespace(owner_id=111)
    bot_owner = SimpleNamespace(id=222)
    guild_owner = SimpleNamespace(id=111)
    regular_user = SimpleNamespace(id=333)

    bot = MagicMock()
    bot.is_owner = AsyncMock(side_effect=lambda u: u.id == 222)

    assert await has_owner_access(bot, guild_owner, guild) is True
    assert await has_owner_access(bot, bot_owner, guild) is True
    assert await has_owner_access(bot, regular_user, guild) is False
