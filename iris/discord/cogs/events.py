import discord
from discord.ext import commands, tasks

from iris.config import Config, log
from iris.services.activity import ActivityProcessor, VoiceSession
from iris.services.notifications import NotificationService
from iris.utils import ensure_utc, utc_now


class EventsCog(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        self.db = bot.db
        self.tracker = bot.tracker

    def cog_load(self):
        if not self.check_inactivity_task.is_running():
            self.check_inactivity_task.start()
        if not self.cleanup_inactive_roles_task.is_running():
            self.cleanup_inactive_roles_task.start()

    def cog_unload(self):
        self.check_inactivity_task.cancel()
        self.cleanup_inactive_roles_task.cancel()

    @staticmethod
    def _get_linked_accounts(guild: discord.Guild, main_id: int, member: discord.Member) -> list[discord.Member]:
        has_alts = main_id != member.id or any(v == main_id for v in Config.USER_MAPPING.values())
        if not has_alts:
            return [member]
        return [m for m in guild.members if Config.get_main_id(m.id) == main_id and not m.bot]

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

    async def _start_voice_tracking(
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
        self.bot.active_voice_sessions[session_key] = VoiceSession(
            started_at=now,
            multiplier=tier,
            is_streaming=bool(is_streaming),
            stream_name=stream_name,
            is_qualified=is_qual,
        )
        await self.db.voice.start_voice_session(
            main_id, guild_id, channel_id, now, tier, is_streaming, stream_name
        )

    async def _finalize_voice_session(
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
            return

        start = ensure_utc(sess_data["joined_at"])
        mins = (now - start).total_seconds() / 60
        if mins <= 0:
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
        if is_qual and member_for_award is not None:
            await self.check_basic_member_award(member_for_award)

    async def _update_stage_roles(self, member: discord.Member, main_id: int) -> None:
        stage1_role = member.guild.get_role(Config.STAGE_1_ROLE_ID)
        stage2_role = member.guild.get_role(Config.STAGE_2_ROLE_ID)
        if not stage1_role and not stage2_role:
            return

        all_linked = self._get_linked_accounts(member.guild, main_id, member)
        needs_stage2_check = any(stage2_role and stage2_role in m.roles for m in all_linked)
        has_stage1 = any(stage1_role and stage1_role in m.roles for m in all_linked)
        if not has_stage1 and not needs_stage2_check:
            return

        data = await self.db.activity.get_user_data(main_id, member.guild.id) if needs_stage2_check else None
        now = utc_now()

        for m in all_linked:
            if stage1_role and stage1_role in m.roles:
                try:
                    if stage2_role and stage2_role not in m.roles:
                        await m.add_roles(stage2_role)
                    await m.remove_roles(stage1_role)
                    await self.db.activity.set_returned_at(main_id, member.guild.id, now)
                except discord.Forbidden:
                    log.warning(f"Forbidden: Could not toggle Stage 1/2 roles for {m.display_name} in {member.guild.name}.")
            elif stage2_role and stage2_role in m.roles and data and data["returned_at"]:
                delta = now - ensure_utc(data["returned_at"])
                if 60 <= delta.total_seconds() <= (Config.STAGE_2_GRACE_DAYS * 24 * 3600):
                    try:
                        await m.remove_roles(stage2_role)
                        await self.db.activity.set_returned_at(main_id, member.guild.id, None)
                    except discord.Forbidden:
                        log.warning(f"Forbidden: Could not remove Stage 2 role from {m.display_name} in {member.guild.name}.")

    @commands.Cog.listener()
    async def on_ready(self):
        await self.tracker.load_franchises()
        log.info(f"Cog Events: Bot ready as {self.bot.user}")

        db_sessions = await self.db.voice.get_active_voice_sessions()
        now = utc_now()

        for guild in self.bot.guilds:
            human_members = [m for m in guild.members if not m.bot]
            records_by_main: dict[int, object] = {}
            for m in human_members:
                mid = Config.get_main_id(m.id)
                if mid not in records_by_main or (m.joined_at and (records_by_main[mid] is None or m.joined_at < records_by_main[mid])):
                    records_by_main[mid] = m.joined_at

            await self.db.activity.ensure_users_exist(guild.id, list(records_by_main.items()))

            for m in human_members:
                await self.tracker.sync_member_games(m)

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
                    if session_key in self.bot.active_voice_sessions:
                        continue

                    linked_accounts = [acc for acc in human_members if Config.get_main_id(acc.id) == main_id]
                    tier, is_streaming, stream_name = ActivityProcessor.get_best_tier(linked_accounts)
                    is_qual = ActivityProcessor.is_qualified(m)

                    if session_key in db_sessions:
                        sess = db_sessions[session_key]
                        self.bot.active_voice_sessions[session_key] = VoiceSession(
                            started_at=ensure_utc(sess["joined_at"]),
                            multiplier=tier,
                            is_streaming=bool(is_streaming),
                            stream_name=stream_name,
                            is_qualified=is_qual,
                        )
                    elif tier > 0:
                        active_channel = self._get_active_voice_channel(linked_accounts, m.voice.channel)
                        await self._start_voice_tracking(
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
                    is_someone_still_in = any(
                        Config.get_main_id(other.id) == main_id
                        and other.voice
                        and other.voice.channel
                        and other.voice.channel.id != Config.AFK_CHANNEL_ID
                        for other in human_members
                    )
                    if not is_someone_still_in:
                        sess_data = db_sessions.pop(session_key)
                        prev = self.bot.active_voice_sessions.pop(session_key, None)
                        await self._finalize_voice_session(
                            main_id,
                            guild,
                            0,
                            now,
                            sess_data["multiplier"],
                            bool(sess_data["is_streaming"]),
                            sess_data.get("stream_name"),
                            prev.is_qualified if prev else False,
                        )

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message):
        if message.author.bot or not message.guild:
            return
        if message.channel.id in Config.EXCLUDED_CHANNELS:
            return

        try:
            points = ActivityProcessor.calculate_message_points(message.content)
            has_media = ActivityProcessor.is_media(message)
            main_id = Config.get_main_id(message.author.id)

            await self.db.activity.record_message_activity(
                main_id,
                message.guild.id,
                message.channel.id,
                points=points,
                has_media=has_media,
                media_bonus=Config.POINTS_MEDIA_BONUS,
                joined_at=getattr(message.author, "joined_at", None),
            )
            await self._update_stage_roles(message.author, main_id)
        except Exception as e:
            log.error(f"Error in on_message handler: {e}")

    @commands.Cog.listener()
    async def on_presence_update(self, before, after):
        await self.tracker.handle_presence_update(before, after)

    @commands.Cog.listener()
    async def on_member_join(self, member: discord.Member):
        if member.bot:
            return
        log.info(f"Member joined: {member} (ID: {member.id})")
        main_id = Config.get_main_id(member.id)
        await self.db.activity.log_membership_event(main_id, member.guild.id, "JOIN", member.joined_at)
        await self.db.activity.update_activity(main_id, member.guild.id)
        if member.joined_at:
            await self.db.activity.update_join_date(main_id, member.guild.id, member.joined_at)

        session = getattr(self.bot, "http_session", None)
        await NotificationService.send_notification(member, Config.WELCOME, session=session)

    @commands.Cog.listener()
    async def on_member_remove(self, member: discord.Member):
        if member.bot:
            return
        log.info(f"Member left: {member} (ID: {member.id})")
        main_id = Config.get_main_id(member.id)
        await self.db.activity.log_membership_event(main_id, member.guild.id, "LEAVE")

        session = getattr(self.bot, "http_session", None)
        await NotificationService.send_notification(member, Config.LEAVE, session=session)

    async def _sync_channel_qualification(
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
            prev_sess = self.bot.active_voice_sessions.get(m_key)
            if prev_sess is None:
                continue

            m_new_qual = ActivityProcessor.is_qualified(other)
            if m_new_qual == prev_sess.is_qualified:
                continue

            m_now = utc_now()
            await self._finalize_voice_session(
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
            await self._start_voice_tracking(
                m_key,
                m_main_id,
                guild.id,
                channel.id,
                m_now,
                prev_sess.multiplier,
                prev_sess.is_streaming,
                prev_sess.stream_name,
                m_new_qual,
            )

    @commands.Cog.listener()
    async def on_voice_state_update(self, member: discord.Member, before, after):
        if member.bot:
            return

        guild = member.guild
        main_id = Config.get_main_id(member.id)
        session_key = (guild.id, main_id)
        now = utc_now()
        linked_accounts = self._get_linked_accounts(guild, main_id, member)
        new_tier, is_streaming, stream_name = ActivityProcessor.get_best_tier(linked_accounts)

        prev_sess = self.bot.active_voice_sessions.get(session_key)
        new_qual = ActivityProcessor.is_qualified(member)
        channel_changed = before.channel != after.channel

        if prev_sess is not None:
            state_changed = (
                new_tier != prev_sess.multiplier
                or stream_name != prev_sess.stream_name
                or new_qual != prev_sess.is_qualified
            )
            if state_changed or channel_changed:
                await self._finalize_voice_session(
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
                if new_tier == 0:
                    self.bot.active_voice_sessions.pop(session_key, None)
                else:
                    active_channel = self._get_active_voice_channel(linked_accounts, after.channel)
                    await self._start_voice_tracking(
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
        elif new_tier > 0:
            active_channel = self._get_active_voice_channel(linked_accounts, after.channel)
            await self._start_voice_tracking(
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
            await self._update_stage_roles(member, main_id)

        affected_channels = []
        if before.channel:
            affected_channels.append(before.channel)
        if after.channel and after.channel != before.channel:
            affected_channels.append(after.channel)

        for channel in affected_channels:
            await self._sync_channel_qualification(guild, channel, member.id)

    async def check_basic_member_award(self, member: discord.Member):
        if Config.BASIC_MEMBER_THRESHOLD_MINS == 0:
            return

        main_id = Config.get_main_id(member.id)
        current_data = await self.db.activity.get_user_data(main_id, member.guild.id)
        if not current_data:
            return

        qual_mins = current_data.get("qualified_voice_minutes", 0)
        if qual_mins < Config.BASIC_MEMBER_THRESHOLD_MINS:
            return

        role = member.guild.get_role(Config.BASIC_MEMBER_ROLE_ID)
        if not role:
            return

        excluded_set = set(Config.BASIC_MEMBER_EXCLUDED_ROLES)
        for m in self._get_linked_accounts(member.guild, main_id, member):
            if role in m.roles or any(r.id in excluded_set for r in m.roles):
                continue
            try:
                await m.add_roles(role)
                log.info(f"Awarded Basic Member role to {m.display_name} ({m.id}) - Qualified: {int(qual_mins)} mins")
                await self.db.activity.log_role(main_id, member.guild.id, role.name, action="ADDED")
            except discord.Forbidden:
                pass

    @commands.Cog.listener()
    async def on_raw_reaction_add(self, payload):
        if not payload.guild_id or payload.channel_id in Config.EXCLUDED_CHANNELS:
            return
        guild = self.bot.get_guild(payload.guild_id)
        if not guild:
            return

        member = payload.member or guild.get_member(payload.user_id)
        if member is None:
            try:
                member = await guild.fetch_member(payload.user_id)
            except (discord.NotFound, discord.Forbidden):
                return
        if member.bot:
            return

        main_id = Config.get_main_id(member.id)
        await self.db.activity.record_reaction_activity(
            main_id,
            guild.id,
            payload.channel_id,
            points=Config.POINTS_REACTION,
            joined_at=getattr(member, "joined_at", None),
        )
        await self._update_stage_roles(member, main_id)

        try:
            channel = self.bot.get_channel(payload.channel_id)
            if not channel:
                return
            message = discord.utils.get(self.bot.cached_messages, id=payload.message_id)
            if not message:
                message = await channel.fetch_message(payload.message_id)
            if message and message.author and not message.author.bot:
                target_main_id = Config.get_main_id(message.author.id)
                if target_main_id != main_id:
                    await self.db.activity.log_reaction_interaction(
                        user_id=main_id,
                        target_user_id=target_main_id,
                        guild_id=guild.id,
                        channel_id=channel.id,
                        message_id=payload.message_id,
                        emoji=str(payload.emoji),
                    )
        except (discord.NotFound, discord.Forbidden):
            pass

    @tasks.loop(hours=Config.CHECK_INTERVAL_HOURS)
    async def check_inactivity_task(self):
        now = utc_now()
        for guild in self.bot.guilds:
            r1 = guild.get_role(Config.STAGE_1_ROLE_ID)
            r2 = guild.get_role(Config.STAGE_2_ROLE_ID)
            if not r1:
                continue

            data = await self.db.activity.get_inactive_users(guild.id, Config.STAGE_1_DAYS)
            for uid, d in data.items():
                if Config.get_main_id(uid) != uid:
                    continue
                members = [m for m in guild.members if Config.get_main_id(m.id) == uid and not m.bot]
                if not members:
                    continue

                inactive_days = (now - ensure_utc(d["last_active"])).days
                for m in members:
                    if inactive_days >= Config.STAGE_1_DAYS:
                        if r1 not in m.roles:
                            try:
                                await m.add_roles(r1)
                                if r2 and r2 in m.roles:
                                    await m.remove_roles(r2)
                                await self.db.activity.set_returned_at(uid, guild.id, None)
                            except discord.Forbidden:
                                pass
                    elif d["returned_at"]:
                        if (now - ensure_utc(d["returned_at"])).days >= Config.STAGE_2_GRACE_DAYS:
                            if r2 and r2 in m.roles:
                                try:
                                    await m.remove_roles(r2)
                                except discord.Forbidden:
                                    pass
                            await self.db.activity.set_returned_at(uid, guild.id, None)

    @check_inactivity_task.before_loop
    async def before_check_inactivity_task(self):
        await self.bot.wait_until_ready()

    @tasks.loop(hours=24)
    async def cleanup_inactive_roles_task(self):
        await self.tracker.cleanup_inactive_roles(self.bot)

    @cleanup_inactive_roles_task.before_loop
    async def before_cleanup_inactive_roles_task(self):
        await self.bot.wait_until_ready()


async def setup(bot):
    await bot.add_cog(EventsCog(bot))
