"""Integration tests for EventsCog voice qualification updates."""

import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest

from iris.discord.cogs.events import EventsCog
from iris.services.activity import VoiceSession


@pytest.mark.asyncio
async def test_events_voice_qualification_no_unbound_error(mock_bot):
    mock_bot.db.voice = MagicMock()
    mock_bot.db.voice.end_voice_session = AsyncMock(return_value=None)
    mock_bot.db.voice.start_voice_session = AsyncMock()
    mock_bot.db.activity = MagicMock()
    mock_bot.db.activity.update_activity = AsyncMock()
    mock_bot.db.activity.get_user_join_date = AsyncMock(return_value=datetime.datetime.now(datetime.timezone.utc))
    mock_bot.db.activity.get_user_data = AsyncMock(return_value=None)
    cog = EventsCog(mock_bot)

    guild = MagicMock(spec=discord.Guild)
    guild.id = 123
    guild.roles = []

    other_member = MagicMock(spec=discord.Member)
    other_member.id = 222
    other_member.bot = False
    other_member.roles = []
    other_member.guild = guild

    channel = MagicMock(spec=discord.VoiceChannel)
    channel.id = 555

    member = MagicMock(spec=discord.Member)
    member.id = 111
    member.bot = False
    member.roles = []
    member.guild = guild
    member.activities = []

    other_member.voice = SimpleNamespace(
        channel=channel, self_mute=False, mute=False, self_deaf=False, deaf=False, self_stream=False, self_video=False
    )
    member.voice = SimpleNamespace(
        channel=channel, self_mute=False, mute=False, self_deaf=False, deaf=False, self_stream=False, self_video=False
    )
    channel.members = [member, other_member]
    guild.members = [member, other_member]

    mock_bot.active_voice_sessions[(123, 222)] = VoiceSession(
        started_at=datetime.datetime.now(datetime.timezone.utc),
        multiplier=2.0,
        is_streaming=False,
        stream_name="Voice",
        is_qualified=False,
    )

    before = SimpleNamespace(channel=None)
    after = SimpleNamespace(channel=channel)

    await cog.on_voice_state_update(member, before, after)
    assert mock_bot.active_voice_sessions[(123, 222)].is_qualified is True
    await mock_bot.close()
