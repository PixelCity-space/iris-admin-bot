"""Voice session state model and voice tier / qualification rules."""

import datetime
from dataclasses import dataclass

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
    channel_id: int = 0


class VoiceRules:
    """Evaluates voice channel peer presence, point tiers, and basic-member qualification."""

    @staticmethod
    def _is_member_deafened(member: discord.Member) -> bool:
        voice = member.voice
        return bool(voice and (voice.self_deaf or voice.deaf))

    @classmethod
    def get_channel_human_main_ids(cls, channel) -> set[int]:
        """Collect unique non-bot, non-deafened main user IDs currently in a voice channel."""
        if not channel:
            return set()
        members = getattr(channel, "members", ())
        if getattr(channel, "type", None) == discord.ChannelType.stage_voice:
            has_speaker = any(
                not m.bot
                and not cls._is_member_deafened(m)
                and not getattr(getattr(m, "voice", None), "suppress", False)
                for m in members
            )
            if not has_speaker:
                return set()
        return {
            Config.get_main_id(m.id)
            for m in members
            if not m.bot and not cls._is_member_deafened(m)
        }

    @classmethod
    def has_human_peer(cls, channel, main_id: int, human_main_ids: set[int] | None = None) -> bool:
        if not channel:
            return False
        if human_main_ids is not None:
            return len(human_main_ids) > 1 or (len(human_main_ids) == 1 and main_id not in human_main_ids)
        resolved = cls.get_channel_human_main_ids(channel)
        return len(resolved) > 1 or (len(resolved) == 1 and main_id not in resolved)

    @staticmethod
    def _is_active_member_voice(member: discord.Member | None) -> bool:
        if not member or not member.voice or not member.voice.channel:
            return False
        channel = member.voice.channel
        afk_ch = getattr(getattr(member, "guild", None), "afk_channel", None)
        if channel.id == Config.AFK_CHANNEL_ID or (afk_ch is not None and channel == afk_ch):
            return False
        return not (member.voice.self_deaf or member.voice.deaf)

    @classmethod
    def is_active_voice(cls, members: list[discord.Member]) -> bool:
        return any(cls._is_active_member_voice(m) for m in members)

    @classmethod
    def get_voice_components(
        cls,
        member: discord.Member | None,
        channel_humans_cache: dict[int, set[int]] | None = None,
    ):
        if not cls._is_active_member_voice(member):
            if member and member.voice and member.voice.channel:
                ch = member.voice.channel
                afk_ch = getattr(getattr(member, "guild", None), "afk_channel", None)
                if ch.id == Config.AFK_CHANNEL_ID or (afk_ch is not None and ch == afk_ch):
                    return 0, 0, 0, None, False, "AFK"
                if member.voice.self_deaf or member.voice.deaf:
                    return 0, 0, 0, None, False, "Deafened"
            return 0, 0, 0, None, False, "Inactive"

        assert member is not None and member.voice is not None and member.voice.channel is not None
        main_id = Config.get_main_id(member.id)
        ch = member.voice.channel
        human_main_ids = None
        if channel_humans_cache is not None:
            human_main_ids = channel_humans_cache.get(ch.id)
            if human_main_ids is None:
                human_main_ids = cls.get_channel_human_main_ids(ch)
                channel_humans_cache[ch.id] = human_main_ids

        if not cls.has_human_peer(ch, main_id, human_main_ids=human_main_ids):
            return 0, 0, 0, None, False, "Solo"
        if getattr(member.voice, "suppress", False):
            return 0, 0, 0, None, False, "Stage Listener"

        base: float = 1 if (member.voice.self_mute or member.voice.mute) else Config.POINTS_VOICE
        desc = "Muted" if base == 1 else "Voice"

        stream_bonus: float = 0
        video_bonus: float = 0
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
    def get_best_tier(
        members: list[discord.Member],
        channel_humans_cache: dict[int, set[int]] | None = None,
    ):
        if not members:
            return 0, False, "Inactive"

        best_base = 0
        max_stream_bonus = 0
        max_video_bonus = 0
        best_stream_name = None
        has_any_streaming = False

        for m in members:
            base, s_bonus, v_bonus, s_name, _, _ = VoiceRules.get_voice_components(
                m, channel_humans_cache=channel_humans_cache
            )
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
            desc = "Voice" if best_base >= 2 else ("Muted" if best_base == 1 else "Deafened/AFK/Solo")
        else:
            desc = " + ".join(status_parts)

        return final_tier, has_any_streaming, desc

    @classmethod
    def is_qualified(
        cls,
        member: discord.Member | None,
        channel_humans_cache: dict[int, set[int]] | None = None,
    ) -> bool:
        if not member or member.bot:
            return False
        if any(role.id in Config.BASIC_MEMBER_EXCLUDED_ROLES for role in member.roles):
            return False
        if not cls._is_active_member_voice(member):
            return False
        assert member is not None and member.voice is not None and member.voice.channel is not None
        if getattr(member.voice, "suppress", False):
            return False
        if member.voice.self_mute or member.voice.mute:
            return False
        ch = member.voice.channel
        human_main_ids = None
        if channel_humans_cache is not None:
            human_main_ids = channel_humans_cache.get(ch.id)
            if human_main_ids is None:
                human_main_ids = cls.get_channel_human_main_ids(ch)
                channel_humans_cache[ch.id] = human_main_ids
        return cls.has_human_peer(ch, Config.get_main_id(member.id), human_main_ids=human_main_ids)

    @classmethod
    def is_any_qualified(
        cls,
        members: list[discord.Member],
        channel_humans_cache: dict[int, set[int]] | None = None,
    ) -> bool:
        return any(cls.is_qualified(m, channel_humans_cache=channel_humans_cache) for m in members)

    @classmethod
    def get_best_active_channel(
        cls,
        linked_accounts: list[discord.Member],
        fallback: discord.abc.GuildChannel | None = None,
        channel_humans_cache: dict[int, set[int]] | None = None,
    ) -> discord.abc.GuildChannel | None:
        """Select the highest-scoring active non-AFK voice channel across linked accounts."""
        best_channel: discord.abc.GuildChannel | None = None
        best_score = -1.0
        for acc in linked_accounts:
            if not cls._is_active_member_voice(acc):
                continue
            assert acc.voice is not None and acc.voice.channel is not None
            base, s_bonus, v_bonus, _, _, _ = cls.get_voice_components(
                acc, channel_humans_cache=channel_humans_cache
            )
            score = float(base + s_bonus + v_bonus)
            if score > best_score:
                best_score = score
                best_channel = acc.voice.channel
        return best_channel if best_channel is not None else fallback

