"""Stateful voice session, qualification, and overlap tracker."""

import discord

from iris.config import Config, log
from iris.services.activity import ActivityProcessor, VoiceSession
from iris.services.inactivity import InactivityService
from iris.utils import ensure_utc, utc_now


class VoiceTracker:
    """Manages active voice sessions, startup recovery, and peer overlap tracking."""

    def __init__(self, bot):
        self.bot = bot
        # Keyed by (guild_id, main_id) to keep multi-guild state isolated.
        self.active_sessions: dict[tuple[int, int], VoiceSession] = {}

    @property
    def db(self):
        return self.bot.db

    @property
    def inactivity(self) -> InactivityService:
        return self.bot.inactivity

    @staticmethod
    def _get_active_voice_channel(
        linked_accounts: list[discord.Member],
        fallback: discord.abc.GuildChannel | None = None,
    ) -> discord.abc.GuildChannel | None:
        return next(
            (
                acc.voice.channel
                for acc in linked_accounts
                if acc.voice and acc.voice.channel and acc.voice.channel.id != Config.AFK_CHANNEL_ID
            ),
            fallback,
        )

    async def _start_tracking(
        self,
        session_key: tuple[int, int],
        main_id: int,
        guild_id: int,
        channel_id: int,
        now,
        tier: float,
        is_streaming: bool,
        stream_name: str | None,
        is_qual: bool,
    ) -> None:
        self.active_sessions[session_key] = VoiceSession(
            started_at=now,
            multiplier=tier,
            is_streaming=bool(is_streaming),
            stream_name=stream_name,
            is_qualified=is_qual,
        )
        await self.db.voice.start_voice_session(
            main_id, guild_id, channel_id, now, tier, is_streaming, stream_name
        )
        log.debug(
            f"Voice session started: main={main_id}, guild={guild_id}, channel={channel_id}, tier={tier}, stream={is_streaming}"
        )

    async def _record_overlaps(
        self,
        main_id: int,
        guild: discord.Guild,
        channel_id: int,
        start,
        now,
    ) -> None:
        if not channel_id:
            return
        channel = guild.get_channel(channel_id)
        if not channel:
            return

        overlaps: list[tuple[int, float]] = []
        seen_partners: set[int] = set()
        for peer in getattr(channel, "members", ()):
            if peer.bot:
                continue
            peer_main_id = Config.get_main_id(peer.id)
            if peer_main_id == main_id or peer_main_id in seen_partners:
                continue
            seen_partners.add(peer_main_id)

            peer_sess = self.active_sessions.get((guild.id, peer_main_id))
            if not peer_sess:
                continue

            overlap_start = max(start, ensure_utc(peer_sess.started_at))
            overlap_mins = (now - overlap_start).total_seconds() / 60
            if overlap_mins > 0:
                overlaps.append((peer_main_id, overlap_mins))

        if overlaps:
            await self.db.voice.record_voice_overlaps(main_id, guild.id, overlaps)

    async def finalize_session(
        self,
        main_id: int,
        guild: discord.Guild,
        channel_id: int,
        now,
        mult: float,
        is_streaming: bool,
        stream_name: str | None,
        is_qual: bool,
        member_for_award: discord.Member | None = None,
    ) -> None:
        sess_data = await self.db.voice.end_voice_session(main_id, guild.id)
        if not sess_data:
            log.debug(f"finalize_session skipped: no active DB session for main={main_id} in {guild.name}")
            return

        start = ensure_utc(sess_data["joined_at"])
        mins = (now - start).total_seconds() / 60
        if mins <= 0:
            log.debug(f"finalize_session ignored non-positive duration ({mins:.3f}m) for main={main_id}")
            return

        await self.db.activity.add_voice_minutes(
            main_id,
            guild.id,
            channel_id,
            mins,
            multiplier=mult,
            is_streaming=bool(is_streaming),
            is_qualified=is_qual,
        )
        if channel_id:
            await self.db.voice.log_voice_session(
                main_id,
                guild.id,
                channel_id,
                start,
                now,
                mins,
                stream_detail=stream_name,
                is_streaming=bool(is_streaming),
            )
            await self._record_overlaps(main_id, guild, channel_id, start, now)
        if is_qual and member_for_award is not None:
            await self.inactivity.check_basic_member_award(member_for_award)

    async def reconcile_guild_on_ready(
        self,
        guild: discord.Guild,
        human_members: list[discord.Member],
        db_sessions: dict[tuple[int, int], dict],
        now,
    ) -> None:
        for m in human_members:
            is_in_voice = (
                m.voice
                and m.voice.channel
                and m.voice.channel.id != Config.AFK_CHANNEL_ID
                and m.voice.channel != guild.afk_channel
            )
            main_id = Config.get_main_id(m.id)
            session_key = (guild.id, main_id)

            if is_in_voice:
                if session_key in self.active_sessions:
                    continue

                linked_accounts = InactivityService.get_linked_accounts(guild, main_id, m)
                tier, is_streaming, stream_name = ActivityProcessor.get_best_tier(linked_accounts)
                is_qual = ActivityProcessor.is_qualified(m)

                if session_key in db_sessions:
                    sess = db_sessions[session_key]
                    self.active_sessions[session_key] = VoiceSession(
                        started_at=ensure_utc(sess["joined_at"]),
                        multiplier=tier,
                        is_streaming=bool(is_streaming),
                        stream_name=stream_name,
                        is_qualified=is_qual,
                    )
                elif ActivityProcessor.is_active_voice(linked_accounts):
                    active_channel = self._get_active_voice_channel(linked_accounts, m.voice.channel)
                    await self._start_tracking(
                        session_key,
                        main_id,
                        guild.id,
                        active_channel.id,
                        now,
                        tier,
                        is_streaming,
                        stream_name,
                        is_qual,
                    )

            elif session_key in db_sessions:
                linked_accounts = InactivityService.get_linked_accounts(guild, main_id, m)
                is_someone_still_in = any(
                    other.voice
                    and other.voice.channel
                    and other.voice.channel.id != Config.AFK_CHANNEL_ID
                    for other in linked_accounts
                )
                if not is_someone_still_in:
                    sess_data = db_sessions.pop(session_key)
                    prev = self.active_sessions.pop(session_key, None)
                    await self.finalize_session(
                        main_id,
                        guild,
                        0,
                        now,
                        sess_data["multiplier"],
                        bool(sess_data["is_streaming"]),
                        sess_data.get("stream_name"),
                        prev.is_qualified if prev else False,
                    )

    async def _sync_channel_members(
        self,
        guild: discord.Guild,
        channel: discord.abc.GuildChannel,
        exclude_member_id: int,
    ) -> None:
        for other in channel.members:
            if other.id == exclude_member_id or other.bot:
                continue
            m_main_id = Config.get_main_id(other.id)
            m_key = (guild.id, m_main_id)
            prev_sess = self.active_sessions.get(m_key)
            if prev_sess is None:
                continue

            linked = InactivityService.get_linked_accounts(guild, m_main_id, other)
            m_new_tier, m_new_stream, m_new_sname = ActivityProcessor.get_best_tier(linked)
            m_new_qual = ActivityProcessor.is_qualified(other)
            if (
                m_new_tier == prev_sess.multiplier
                and m_new_stream == prev_sess.is_streaming
                and m_new_sname == prev_sess.stream_name
                and m_new_qual == prev_sess.is_qualified
            ):
                continue

            m_now = utc_now()
            await self.finalize_session(
                m_main_id,
                guild,
                channel.id,
                m_now,
                prev_sess.multiplier,
                prev_sess.is_streaming,
                prev_sess.stream_name,
                prev_sess.is_qualified,
                member_for_award=other,
            )
            await self._start_tracking(
                m_key,
                m_main_id,
                guild.id,
                channel.id,
                m_now,
                m_new_tier,
                m_new_stream,
                m_new_sname,
                m_new_qual,
            )

    async def handle_voice_state_update(self, member: discord.Member, before, after) -> None:
        if member.bot:
            return

        guild = member.guild
        main_id = Config.get_main_id(member.id)
        session_key = (guild.id, main_id)
        now = utc_now()
        linked_accounts = InactivityService.get_linked_accounts(guild, main_id, member)
        active_now = ActivityProcessor.is_active_voice(linked_accounts)
        new_tier, is_streaming, stream_name = ActivityProcessor.get_best_tier(linked_accounts)

        prev_sess = self.active_sessions.get(session_key)
        new_qual = ActivityProcessor.is_qualified(member)
        channel_changed = before.channel != after.channel

        if prev_sess is not None:
            state_changed = (
                new_tier != prev_sess.multiplier
                or is_streaming != prev_sess.is_streaming
                or stream_name != prev_sess.stream_name
                or new_qual != prev_sess.is_qualified
            )
            if not active_now or state_changed or channel_changed:
                await self.finalize_session(
                    main_id,
                    guild,
                    before.channel.id if before.channel else 0,
                    now,
                    prev_sess.multiplier,
                    prev_sess.is_streaming,
                    prev_sess.stream_name,
                    prev_sess.is_qualified,
                    member_for_award=member,
                )
                if not active_now:
                    self.active_sessions.pop(session_key, None)
                else:
                    active_channel = self._get_active_voice_channel(linked_accounts, after.channel)
                    await self._start_tracking(
                        session_key,
                        main_id,
                        guild.id,
                        active_channel.id if active_channel else 0,
                        now,
                        new_tier,
                        is_streaming,
                        stream_name,
                        new_qual,
                    )
        elif active_now:
            active_channel = self._get_active_voice_channel(linked_accounts, after.channel)
            await self._start_tracking(
                session_key,
                main_id,
                guild.id,
                active_channel.id if active_channel else 0,
                now,
                new_tier,
                is_streaming,
                stream_name,
                new_qual,
            )
            await self.db.activity.update_activity(main_id, guild.id)
            await self.inactivity.update_stage_roles(member, main_id)

        affected_channels = []
        if before.channel:
            affected_channels.append(before.channel)
        if after.channel and after.channel != before.channel:
            affected_channels.append(after.channel)

        for channel in affected_channels:
            await self._sync_channel_members(guild, channel, member.id)
