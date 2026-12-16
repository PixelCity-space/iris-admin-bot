"""Stateful voice session, qualification, and overlap tracker."""

import asyncio

import discord

from iris.config import Config, log
from iris.discord.members import get_linked_accounts
from iris.services.inactivity import InactivityService
from iris.services.voice_rules import VoiceRules, VoiceSession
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
        channel_humans_cache: dict[int, set[int]] | None = None,
    ) -> discord.abc.GuildChannel | None:
        best_channel: discord.abc.GuildChannel | None = None
        best_score = -1.0
        for acc in linked_accounts:
            if (
                not acc.voice
                or not acc.voice.channel
                or acc.voice.channel.id == Config.AFK_CHANNEL_ID
                or acc.voice.channel == getattr(acc.guild, "afk_channel", None)
                or acc.voice.self_deaf
                or acc.voice.deaf
            ):
                continue
            base, s_bonus, v_bonus, _, _, _ = VoiceRules.get_voice_components(
                acc, channel_humans_cache=channel_humans_cache
            )
            score = float(base + s_bonus + v_bonus)
            if score > best_score:
                best_score = score
                best_channel = acc.voice.channel
        return best_channel if best_channel is not None else fallback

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
        touch_activity: bool = False,
    ) -> None:
        self.active_sessions[session_key] = VoiceSession(
            started_at=now,
            multiplier=tier,
            is_streaming=is_streaming,
            stream_name=stream_name,
            is_qualified=is_qual,
            channel_id=channel_id,
        )
        await self.db.voice.start_voice_session(
            main_id,
            guild_id,
            channel_id,
            now,
            tier,
            is_streaming,
            stream_name,
            is_qualified=is_qual,
            touch_activity=touch_activity,
        )
        log.debug(
            f"Voice session started: main={main_id}, guild={guild_id}, channel={channel_id}, tier={tier}, stream={is_streaming}"
        )

    def _collect_overlaps(
        self,
        main_id: int,
        guild: discord.Guild,
        channel_id: int,
        start,
        now,
        extra_channel_ids: tuple[int, ...] = (),
        exclude_member_id: int | None = None,
    ) -> list[tuple[int, float]]:
        target_channel_ids: list[int] = []
        seen_cids: set[int] = set()
        for cid in (channel_id, *extra_channel_ids):
            if cid and cid not in seen_cids:
                seen_cids.add(cid)
                target_channel_ids.append(cid)
        for acc in get_linked_accounts(guild, main_id):
            if exclude_member_id is not None and acc.id == exclude_member_id:
                continue
            if VoiceRules._is_active_member_voice(acc) and acc.voice and acc.voice.channel:
                cid = acc.voice.channel.id
                if cid not in seen_cids:
                    seen_cids.add(cid)
                    target_channel_ids.append(cid)

        if not target_channel_ids:
            return []

        overlaps: list[tuple[int, float]] = []
        seen_partners: set[int] = set()
        for cid in target_channel_ids:
            channel = guild.get_channel(cid)
            if not channel:
                log.debug(f"Skipped overlap collection for main={main_id} in {guild.name}: channel {cid} not in cache.")
                continue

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
        return overlaps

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
        extra_channel_ids: tuple[int, ...] = (),
        exclude_overlap_member_id: int | None = None,
    ) -> None:
        basic_role = (
            guild.get_role(Config.BASIC_MEMBER_ROLE_ID)
            if (is_qual and member_for_award is not None and Config.BASIC_MEMBER_THRESHOLD_MINS > 0)
            else None
        )
        excluded_set = set(Config.BASIC_MEMBER_EXCLUDED_ROLES)
        needs_award_check = (
            basic_role is not None
            and member_for_award is not None
            and any(
                basic_role not in acc.roles and not any(r.id in excluded_set for r in acc.roles)
                for acc in get_linked_accounts(guild, main_id, member_for_award)
            )
        )
        tx_stats: dict | None = {} if needs_award_check else None

        mins = await self.db.voice.finalize_voice_session_tx(
            main_id,
            guild.id,
            channel_id,
            now,
            mult,
            is_streaming,
            stream_name,
            is_qual,
            overlap_fn=lambda start: self._collect_overlaps(
                main_id,
                guild,
                channel_id,
                start,
                now,
                extra_channel_ids=extra_channel_ids,
                exclude_member_id=exclude_overlap_member_id,
            ),
            out_stats=tx_stats,
        )
        if mins is None:
            if (guild.id, main_id) in self.active_sessions:
                log.warning(
                    f"Voice session drift: active in memory but missing in DB during finalize "
                    f"(main={main_id}, guild={guild.id}, channel={channel_id})."
                )
            else:
                log.debug(
                    f"finalize_session skipped: no active DB session for main={main_id}, "
                    f"guild={guild.id}, channel={channel_id}"
                )
            return
        if mins <= 0:
            log.debug(
                f"finalize_session ignored non-positive duration ({mins:.3f}m) for "
                f"main={main_id}, guild={guild.id}, channel={channel_id}"
            )
            return
        log.debug(
            f"Voice session finalized: main={main_id}, guild={guild.id}, channel={channel_id}, "
            f"mins={mins:.2f}, mult={mult}, qualified={is_qual}, stream={is_streaming}"
        )
        if needs_award_check and member_for_award is not None and tx_stats is not None:
            await self.inactivity.check_basic_member_award(
                member_for_award,
                qualified_minutes=tx_stats.get("qualified_voice_minutes"),
            )

    async def reconcile_guild_on_ready(
        self,
        guild: discord.Guild,
        human_members: list[discord.Member],
        db_sessions: dict[tuple[int, int], dict],
        now,
    ) -> None:
        pending_coros = []
        sessions_to_start: list[tuple] = []
        handled_keys: set[tuple[int, int]] = set()
        recovered_count = 0
        finalized_count = 0
        channel_humans_cache: dict[int, set[int]] = {}
        sem = asyncio.Semaphore(8)

        async def _run_guarded(coro):
            async with sem:
                await coro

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
                if session_key in self.active_sessions or session_key in handled_keys:
                    continue
                handled_keys.add(session_key)

                linked_accounts = get_linked_accounts(guild, main_id, m)
                tier, is_streaming, stream_name = VoiceRules.get_best_tier(
                    linked_accounts, channel_humans_cache=channel_humans_cache
                )
                is_qual = VoiceRules.is_any_qualified(linked_accounts, channel_humans_cache=channel_humans_cache)

                voice_channel = m.voice.channel if m.voice else None
                active_channel = self._get_active_voice_channel(
                    linked_accounts, voice_channel, channel_humans_cache=channel_humans_cache
                )
                if active_channel is None:
                    log.debug(f"Skipped startup voice recovery for {session_key}: no active non-AFK channel.")
                    continue

                if session_key in db_sessions:
                    sess = db_sessions[session_key]
                    started_at = ensure_utc(sess["joined_at"])
                    if started_at is None:
                        raise ValueError(
                            f"Corrupt active_voice_sessions row for {session_key}: joined_at must not be None"
                        )
                    old_mult = float(sess["multiplier"])
                    old_stream = bool(sess["is_streaming"])
                    old_qual = bool(sess["is_qualified"])
                    chan_raw = sess["channel_id"]
                    if not chan_raw or int(chan_raw) <= 0:
                        raise ValueError(
                            f"Corrupt active_voice_sessions row for {session_key}: channel_id must be positive, got {chan_raw!r}"
                        )
                    old_chan_id = int(chan_raw)
                    if (
                        old_mult == float(tier)
                        and old_stream == is_streaming
                        and old_qual == is_qual
                        and old_chan_id == active_channel.id
                    ):
                        self.active_sessions[session_key] = VoiceSession(
                            started_at=started_at,
                            multiplier=tier,
                            is_streaming=is_streaming,
                            stream_name=stream_name,
                            is_qualified=is_qual,
                            channel_id=old_chan_id,
                        )
                        recovered_count += 1
                    else:
                        # Split downtime at the pre-downtime tier before starting the post-boot tier at `now`.
                        pending_coros.append(
                            _run_guarded(
                                self.finalize_session(
                                    main_id,
                                    guild,
                                    old_chan_id,
                                    now,
                                    old_mult,
                                    old_stream,
                                    sess.get("stream_name"),
                                    old_qual,
                                )
                            )
                        )
                        if VoiceRules.is_active_voice(linked_accounts):
                            self.active_sessions[session_key] = VoiceSession(
                                started_at=now,
                                multiplier=tier,
                                is_streaming=is_streaming,
                                stream_name=stream_name,
                                is_qualified=is_qual,
                                channel_id=active_channel.id,
                            )
                            sessions_to_start.append(
                                (main_id, guild.id, active_channel.id, now, tier, is_streaming, stream_name, is_qual)
                            )
                        finalized_count += 1
                elif VoiceRules.is_active_voice(linked_accounts):
                    self.active_sessions[session_key] = VoiceSession(
                        started_at=now,
                        multiplier=tier,
                        is_streaming=is_streaming,
                        stream_name=stream_name,
                        is_qualified=is_qual,
                        channel_id=active_channel.id,
                    )
                    sessions_to_start.append(
                        (main_id, guild.id, active_channel.id, now, tier, is_streaming, stream_name, is_qual)
                    )

            elif session_key in db_sessions and session_key not in handled_keys:
                linked_accounts = get_linked_accounts(guild, main_id, m)
                is_someone_still_in = any(
                    other.voice
                    and other.voice.channel
                    and other.voice.channel.id != Config.AFK_CHANNEL_ID
                    and other.voice.channel != guild.afk_channel
                    for other in linked_accounts
                )
                if not is_someone_still_in:
                    handled_keys.add(session_key)
                    finalized_count += 1
                    sess_data = db_sessions.pop(session_key)
                    prev = self.active_sessions.pop(session_key, None)
                    chan_id = sess_data.get("channel_id")
                    if not chan_id:
                        raise ValueError(
                            f"Corrupt active_voice_sessions row for {session_key}: channel_id must be positive, got {chan_id!r}"
                        )
                    pending_coros.append(
                        _run_guarded(
                            self.finalize_session(
                                main_id,
                                guild,
                                int(chan_id),
                                now,
                                sess_data["multiplier"],
                                bool(sess_data["is_streaming"]),
                                sess_data.get("stream_name"),
                                prev.is_qualified if prev else bool(sess_data["is_qualified"]),
                            )
                        )
                    )

        # Finalize any orphaned DB sessions for this guild whose members left while the bot was offline.
        for session_key in list(db_sessions.keys()):
            gid, main_id = session_key
            if gid != guild.id or session_key in handled_keys:
                continue
            handled_keys.add(session_key)
            finalized_count += 1
            sess_data = db_sessions.pop(session_key)
            prev = self.active_sessions.pop(session_key, None)
            chan_id = sess_data.get("channel_id")
            if not chan_id:
                raise ValueError(
                    f"Corrupt active_voice_sessions row for {session_key}: channel_id must be positive, got {chan_id!r}"
                )
            pending_coros.append(
                _run_guarded(
                    self.finalize_session(
                        main_id,
                        guild,
                        int(chan_id),
                        now,
                        sess_data["multiplier"],
                        bool(sess_data["is_streaming"]),
                        sess_data.get("stream_name"),
                        prev.is_qualified if prev else bool(sess_data["is_qualified"]),
                    )
                )
            )

        if pending_coros:
            await asyncio.gather(*pending_coros)
        if sessions_to_start:
            await self.db.voice.start_voice_sessions_batch(sessions_to_start)
        if recovered_count or sessions_to_start or finalized_count:
            log.info(
                f"Voice startup reconcile for {guild.name} ({guild.id}): "
                f"recovered={recovered_count}, started={len(sessions_to_start)}, finalized={finalized_count}."
            )
        else:
            log.debug(f"Voice startup reconcile for {guild.name} ({guild.id}): no active or orphaned sessions.")

    async def _sync_channel_members(
        self,
        guild: discord.Guild,
        channel: discord.abc.GuildChannel,
        exclude_member_id: int,
        channel_humans_cache: dict[int, set[int]] | None = None,
        *,
        is_join: bool | None = None,
        actor_main_id: int | None = None,
    ) -> None:
        if channel_humans_cache is None:
            channel_humans_cache = {}
        human_main_ids = channel_humans_cache.get(channel.id)
        if human_main_ids is None:
            human_main_ids = VoiceRules.get_channel_human_main_ids(channel)
            channel_humans_cache[channel.id] = human_main_ids

        # Peer tiers/qualification only change when a channel crosses the 1 <-> 2 human peer boundary.
        if is_join is True and len(human_main_ids) >= 3:
            return
        if is_join is False and len(human_main_ids) >= 2:
            return

        transitions = []
        seen_mains: set[int] = set()
        for other in getattr(channel, "members", ()):
            if other.id == exclude_member_id or other.bot:
                continue
            m_main_id = Config.get_main_id(other.id)
            if m_main_id == actor_main_id or m_main_id in seen_mains:
                continue
            seen_mains.add(m_main_id)

            m_key = (guild.id, m_main_id)
            prev_sess = self.active_sessions.get(m_key)
            if prev_sess is None:
                continue

            linked = get_linked_accounts(guild, m_main_id, other)
            m_new_tier, m_new_stream, m_new_sname = VoiceRules.get_best_tier(
                linked, channel_humans_cache=channel_humans_cache
            )
            m_new_qual = VoiceRules.is_any_qualified(linked, channel_humans_cache=channel_humans_cache)
            if (
                m_new_tier == prev_sess.multiplier
                and m_new_stream == prev_sess.is_streaming
                and m_new_sname == prev_sess.stream_name
                and m_new_qual == prev_sess.is_qualified
            ):
                continue
            transitions.append((m_key, m_main_id, other, prev_sess, m_new_tier, m_new_stream, m_new_sname, m_new_qual))

        if not transitions:
            return

        m_now = utc_now()
        sem = asyncio.Semaphore(5)

        async def _finalize_transition(item):
            m_key, m_main_id, other, prev_sess, m_new_tier, m_new_stream, m_new_sname, m_new_qual = item
            async with sem:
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
                self.active_sessions[m_key] = VoiceSession(
                    started_at=m_now,
                    multiplier=m_new_tier,
                    is_streaming=bool(m_new_stream),
                    stream_name=m_new_sname,
                    is_qualified=m_new_qual,
                    channel_id=channel.id,
                )
                log.debug(
                    f"Peer voice state synced: main={m_main_id}, guild={guild.id}, channel={channel.id}, "
                    f"tier={prev_sess.multiplier}->{m_new_tier}, qualified={prev_sess.is_qualified}->{m_new_qual}"
                )
            return (m_main_id, guild.id, channel.id, m_now, m_new_tier, m_new_stream, m_new_sname, m_new_qual)

        start_records = await asyncio.gather(*(_finalize_transition(item) for item in transitions))
        if start_records:
            await self.db.voice.start_voice_sessions_batch(list(start_records))

    async def handle_voice_state_update(self, member: discord.Member, before, after) -> None:
        if member.bot:
            return

        guild = member.guild
        main_id = Config.get_main_id(member.id)
        session_key = (guild.id, main_id)
        now = utc_now()
        channel_humans_cache: dict[int, set[int]] = {}
        linked_accounts = get_linked_accounts(guild, main_id, member)
        active_now = VoiceRules.is_active_voice(linked_accounts)
        new_tier, is_streaming, stream_name = VoiceRules.get_best_tier(
            linked_accounts, channel_humans_cache=channel_humans_cache
        )

        prev_sess = self.active_sessions.get(session_key)
        new_qual = VoiceRules.is_any_qualified(linked_accounts, channel_humans_cache=channel_humans_cache)
        channel_changed = before.channel != after.channel

        if prev_sess is not None:
            active_channel = (
                self._get_active_voice_channel(
                    linked_accounts, after.channel, channel_humans_cache=channel_humans_cache
                )
                if active_now
                else None
            )
            next_channel_id = active_channel.id if active_channel else 0
            if prev_sess.channel_id <= 0:
                raise ValueError(
                    f"Corrupt in-memory VoiceSession for {session_key}: channel_id must be positive, got {prev_sess.channel_id!r}"
                )
            session_channel_id = prev_sess.channel_id
            extra_cids = (before.channel.id,) if (before.channel and before.channel.id != session_channel_id) else ()
            state_changed = (
                new_tier != prev_sess.multiplier
                or is_streaming != prev_sess.is_streaming
                or stream_name != prev_sess.stream_name
                or new_qual != prev_sess.is_qualified
                or (active_now and next_channel_id != session_channel_id)
            )
            if not active_now or state_changed or channel_changed:
                await self.finalize_session(
                    main_id,
                    guild,
                    session_channel_id,
                    now,
                    prev_sess.multiplier,
                    prev_sess.is_streaming,
                    prev_sess.stream_name,
                    prev_sess.is_qualified,
                    member_for_award=member,
                    extra_channel_ids=extra_cids,
                    exclude_overlap_member_id=member.id,
                )
                if not active_now:
                    self.active_sessions.pop(session_key, None)
                elif active_channel is None:
                    log.error(
                        f"Cannot restart voice tracking for active session {session_key} (member={member.id}): "
                        f"no active non-AFK channel resolved."
                    )
                    self.active_sessions.pop(session_key, None)
                else:
                    await self._start_tracking(
                        session_key,
                        main_id,
                        guild.id,
                        next_channel_id,
                        now,
                        new_tier,
                        is_streaming,
                        stream_name,
                        new_qual,
                    )
            await self.inactivity.update_stage_roles(member, main_id)
        elif active_now:
            active_channel = self._get_active_voice_channel(
                linked_accounts, after.channel, channel_humans_cache=channel_humans_cache
            )
            if active_channel is None:
                log.error(
                    f"Cannot start voice tracking for {session_key} (member={member.id}): "
                    f"active_now=True but no active non-AFK channel resolved."
                )
            else:
                await self._start_tracking(
                    session_key,
                    main_id,
                    guild.id,
                    active_channel.id,
                    now,
                    new_tier,
                    is_streaming,
                    stream_name,
                    new_qual,
                    touch_activity=True,
                )
                await self.inactivity.update_stage_roles(member, main_id)
        elif after.channel is not None:
            log.debug(
                f"Voice state inactive for main={main_id}, member={member.id} in {guild.name} ({guild.id}) "
                f"(channel={after.channel.id}, deaf={after.self_deaf or after.deaf})."
            )

        deaf_changed = bool(getattr(before, "self_deaf", False) or getattr(before, "deaf", False)) != bool(
            getattr(after, "self_deaf", False) or getattr(after, "deaf", False)
        )
        if not channel_changed:
            if deaf_changed and after.channel:
                await self._sync_channel_members(
                    guild,
                    after.channel,
                    member.id,
                    channel_humans_cache=channel_humans_cache,
                    is_join=None,
                    actor_main_id=main_id,
                )
            return

        if before.channel:
            await self._sync_channel_members(
                guild,
                before.channel,
                member.id,
                channel_humans_cache=channel_humans_cache,
                is_join=False,
                actor_main_id=main_id,
            )
        if after.channel:
            await self._sync_channel_members(
                guild,
                after.channel,
                member.id,
                channel_humans_cache=channel_humans_cache,
                is_join=True,
                actor_main_id=main_id,
            )
