from dataclasses import dataclass
import datetime
import re

import discord

from iris.config import Config


@dataclass
class VoiceSession:
    """In-memory active voice tracking state for a (guild_id, main_id) pair."""

    started_at: datetime.datetime
    multiplier: float
    is_streaming: bool
    stream_name: str | None
    is_qualified: bool


class ActivityProcessor:
    """Calculates activity points, media detection, and voice participation tiers."""

    _compiled_patterns_src: tuple[str, ...] = ()
    _compiled_patterns: list[re.Pattern] = []

    @classmethod
    def _get_media_patterns(cls) -> list[re.Pattern]:
        current = tuple(Config.MEDIA_PATTERNS)
        if current != cls._compiled_patterns_src:
            cls._compiled_patterns = [re.compile(p, re.IGNORECASE) for p in current]
            cls._compiled_patterns_src = current
        return cls._compiled_patterns

    @staticmethod
    def calculate_message_points(content: str) -> float:
        score = Config.POINTS_MESSAGE_BASE
        length_bonus = len(content) / Config.POINTS_MESSAGE_SCALE
        score += min(length_bonus, Config.POINTS_MESSAGE_MAX)
        return score

    @classmethod
    def contains_media(cls, content: str) -> bool:
        if not content:
            return False
        return any(pattern.search(content) for pattern in cls._get_media_patterns())

    @classmethod
    def is_media(cls, message: discord.Message | None) -> bool:
        if not message:
            return False
        if message.attachments:
            return True
        return cls.contains_media(message.content)

    @staticmethod
    def get_voice_components(member: discord.Member | None):
        if not member or not member.voice or not member.voice.channel:
            return 0, 0, 0, None, False, "Inactive"

        if member.voice.channel.id == Config.AFK_CHANNEL_ID:
            return 0, 0, 0, None, False, "AFK"

        base = 2
        desc = "Voice"
        if member.voice.self_deaf or member.voice.deaf:
            base = 0
            desc = "Deafened"
        elif member.voice.self_mute or member.voice.mute:
            base = 1
            desc = "Muted"

        stream_bonus = 0
        video_bonus = 0
        is_streaming = False
        stream_name = None

        if member.voice.self_stream:
            is_streaming = True
            stream_bonus = Config.POINTS_STREAM_BONUS
            stream_name = Config.DEFAULT_STREAM_NAME
            for activity in member.activities:
                if activity.type == discord.ActivityType.playing:
                    stream_name = activity.name
                    break

        if member.voice.self_video:
            video_bonus = Config.POINTS_VIDEO_BONUS

        return base, stream_bonus, video_bonus, stream_name, is_streaming, desc

    @staticmethod
    def get_best_tier(members: list[discord.Member]):
        if not members:
            return 0, False, "Inactive"

        best_base = 0
        max_stream_bonus = 0
        max_video_bonus = 0
        best_stream_name = None
        has_any_streaming = False

        for m in members:
            base, s_bonus, v_bonus, s_name, _, _ = ActivityProcessor.get_voice_components(m)
            if base > best_base:
                best_base = base
            if s_bonus > max_stream_bonus:
                max_stream_bonus = s_bonus
                best_stream_name = s_name
                has_any_streaming = True
            if v_bonus > max_video_bonus:
                max_video_bonus = v_bonus

        final_tier = best_base + max_stream_bonus + max_video_bonus

        status_parts = []
        if has_any_streaming:
            status_parts.append(f"Streaming: {best_stream_name}")
        if max_video_bonus > 0:
            status_parts.append("Video")

        if not status_parts:
            desc = "Voice" if best_base == 2 else ("Muted" if best_base == 1 else "Deafened/AFK")
        else:
            desc = " + ".join(status_parts)

        return final_tier, has_any_streaming, desc

    @staticmethod
    def is_qualified(member: discord.Member | None) -> bool:
        if not member or member.bot:
            return False
        if any(role.id in Config.BASIC_MEMBER_EXCLUDED_ROLES for role in member.roles):
            return False
        if not member.voice or not member.voice.channel:
            return False
        if member.voice.self_mute or member.voice.mute or member.voice.self_deaf or member.voice.deaf:
            return False
        return any(not m.bot and m.id != member.id for m in member.voice.channel.members)

