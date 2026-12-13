"""Unit tests for iris.services.stats.StatsEngine."""

import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from iris.services.activity import VoiceSession
from iris.services.stats import LeaderboardEntry, StatsEngine, UserProfileStats


@pytest.mark.asyncio
async def test_stats_engine_multi_guild_isolation_and_period_stats():
    db = MagicMock()
    db.activity = MagicMock()
    db.activity.get_leaderboard_data = AsyncMock(
        return_value={1: {"messages": 10, "reactions": 2, "voice": 5, "points": 50, "stream": 0, "media": 1}}
    )
    db.activity.get_user_data = AsyncMock(return_value=None)
    db.activity.get_user_rank = AsyncMock(return_value=12)
    db.activity.get_user_stats_for_period = AsyncMock(
        return_value={"messages": 4, "reactions": 3, "voice": 10, "points": 25, "stream": 2, "media": 1, "spotify": 0}
    )

    now = datetime.datetime.now(datetime.timezone.utc)
    live_voice_sessions = {
        (100, 1): VoiceSession(
            started_at=now - datetime.timedelta(minutes=5),
            multiplier=2.0,
            is_streaming=False,
            stream_name="Voice",
            is_qualified=True,
        ),
        (200, 999): VoiceSession(
            started_at=now - datetime.timedelta(minutes=30),
            multiplier=4.0,
            is_streaming=True,
            stream_name="Streaming: X",
            is_qualified=True,
        ),
    }

    bot = SimpleNamespace(active_voice_sessions=live_voice_sessions)
    engine = StatsEngine(db, bot=bot)

    guild = SimpleNamespace(id=100, members=[])
    user = SimpleNamespace(id=42)

    top_10, profile = await engine.get_leaderboard(
        guild, user=user, timeframe="weekly", live_voice_sessions=live_voice_sessions
    )
    assert all(isinstance(e, LeaderboardEntry) for e in top_10)
    uids = [entry.user_id for entry in top_10]
    assert 1 in uids
    assert 999 not in uids

    assert isinstance(profile, UserProfileStats)
    assert profile.rank == 12
    assert profile.points == 25
    assert profile.voice_minutes == 10
    assert profile.message_count == 4
    assert profile.media_count == 1


@pytest.mark.asyncio
async def test_stats_engine_top10_profile_preserves_spotify_and_last_active():
    db_last_active = datetime.datetime(2026, 12, 10, 18, 30)
    db = MagicMock()
    db.activity = MagicMock()
    db.activity.get_leaderboard_data = AsyncMock(
        return_value={1: {"messages": 20, "reactions": 5, "voice": 30.0, "points": 200.0, "stream": 0.0, "media": 2}}
    )
    db.activity.get_user_data = AsyncMock(
        return_value={"spotify_minutes": 145.5, "last_active": db_last_active}
    )

    engine = StatsEngine(db)
    guild = SimpleNamespace(id=100, members=[])
    user = SimpleNamespace(id=1)

    top_10, profile = await engine.get_leaderboard(guild, user=user, timeframe="alltime")
    assert len(top_10) == 1
    assert profile is not None
    assert profile.rank == 1
    assert profile.spotify_minutes == 145.5
    assert profile.last_active == db_last_active
