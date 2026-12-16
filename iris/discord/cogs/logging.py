"""Real-time Discord audit log forwarder cog."""

from collections.abc import Awaitable, Callable
from typing import cast

import discord
from discord.ext import commands

from iris.config import Config, Messages, log
from iris.discord.checks import is_loggable_author_id, is_loggable_user
from iris.utils import ensure_utc, parse_color, utc_now


class LoggingCog(commands.Cog):
    """Forwards real-time guild, message, voice, and command audit events to configured log channels."""

    def __init__(self, bot):
        self.bot = bot
        self.db = bot.db
        self._warned_missing_channels: set[tuple[str, int]] = set()
        self._warned_missing_audit_perm: set[int] = set()

    def get_log_channel(self, event_name: str):
        if not Config.LOGGING.get("enabled", False):
            return None

        event_cfg = Config.LOGGING.get("events", {}).get(event_name, {})
        if not event_cfg.get("enabled", False):
            return None

        channel_id = event_cfg.get("channel_id") or Config.LOGGING.get("global_channel_id")
        if not channel_id:
            return None
        cid = int(channel_id)
        channel = self.bot.get_channel(cid)
        if channel is None:
            warn_key = (event_name, cid)
            if warn_key not in self._warned_missing_channels:
                self._warned_missing_channels.add(warn_key)
                log.warning(f"Audit log channel {cid} for event '{event_name}' not found in bot cache.")
        else:
            self._warned_missing_channels.discard((event_name, cid))
        return channel

    @staticmethod
    async def _send_embed(channel, embed: discord.Embed) -> None:
        try:
            await channel.send(embed=embed)
        except discord.Forbidden:
            log.warning(f"Forbidden: Missing send_messages/embed_links permission in log channel #{getattr(channel, 'name', channel.id)}")
        except discord.HTTPException as e:
            log.error(f"HTTP error sending audit embed to channel {channel.id}: {e}", exc_info=True)

    @staticmethod
    def create_base_embed(member, title: str, color: int | str) -> discord.Embed:
        embed = discord.Embed(
            description=title,
            color=parse_color(color, Config.COLOR_PRIMARY),
            timestamp=utc_now(),
        )
        embed.set_author(name=f"@{member.name}", icon_url=member.display_avatar.url)
        return embed

    @staticmethod
    def add_footer_info(embed: discord.Embed, user_id: int) -> None:
        embed.set_footer(text=Messages.LOG_FOOTER_USER_ID.format(id=user_id))

    def _is_archived_author_allowed(self, user_id: int | str | None, is_bot: bool) -> bool:
        return is_loggable_author_id(self.bot.user, user_id, is_bot, is_guild=True)

    def _build_archived_embed(
        self,
        archive_msg: dict,
        title: str,
        color: int,
        fallback_message_id: int | None = None,
    ) -> discord.Embed:
        embed = discord.Embed(description=title, color=color, timestamp=utc_now())
        uid = archive_msg.get("user_id")
        username = archive_msg.get("username")
        if username:
            user_obj = self.bot.get_user(uid) if uid else None
            if user_obj:
                embed.set_author(name=f"@{user_obj.name}", icon_url=user_obj.display_avatar.url)
            else:
                embed.set_author(name=f"@{username}")
            if uid is not None:
                self.add_footer_info(embed, int(uid))
        elif fallback_message_id is not None:
            embed.set_footer(text=Messages.LOG_FOOTER_MSG_ID.format(id=fallback_message_id))
        return embed

    def should_log_user(self, user, is_guild: bool = True) -> bool:
        return is_loggable_user(self.bot.user, user, is_guild=is_guild)

    async def _get_audit_log_users_map(
        self,
        guild: discord.Guild,
        action_type,
        target_ids: set[int] | None = None,
        max_age_seconds: int = 15,
    ) -> dict[int, discord.abc.User | None]:
        if not guild.me:
            log.debug(f"Skipped audit log lookup in guild {guild.id}: guild.me not cached.")
            return {}
        if not guild.me.guild_permissions.view_audit_log:
            if guild.id not in self._warned_missing_audit_perm:
                self._warned_missing_audit_perm.add(guild.id)
                log.warning(f"Missing view_audit_log permission in {guild.name} ({guild.id}); audit moderator lookups skipped.")
            return {}
        self._warned_missing_audit_perm.discard(guild.id)
        if target_ids is not None and not target_ids:
            return {}
        limit = max(5, len(target_ids) + 5) if target_ids is not None else 5
        now = utc_now()
        found: dict[int, discord.abc.User | None] = {}
        try:
            async for entry in guild.audit_logs(action=action_type, limit=limit):
                created_at = ensure_utc(entry.created_at) if entry.created_at else None
                if created_at and (now - created_at).total_seconds() > max_age_seconds:
                    break
                if entry.target:
                    tid = int(entry.target.id)
                    if (target_ids is None or tid in target_ids) and tid not in found:
                        found[tid] = entry.user
                        if target_ids is not None and len(found) == len(target_ids):
                            break
        except discord.Forbidden:
            log.warning(f"Forbidden: Could not read audit logs for {action_type} in {guild.name}.")
        except discord.HTTPException as e:
            log.warning(f"HTTP error reading audit logs for {action_type} in {guild.name}: {e}", exc_info=True)
        return found

    async def get_audit_log_user(
        self,
        guild: discord.Guild,
        action_type,
        target_id=None,
        max_age_seconds: int = 15,
    ):
        target_set = {target_id} if target_id is not None else None
        users_map = await self._get_audit_log_users_map(guild, action_type, target_set, max_age_seconds=max_age_seconds)
        if target_id is not None:
            return users_map.get(target_id)
        return next(iter(users_map.values()), None)

    def _build_audit_embed_from_user(self, user, title: str, color: int):
        if user and not self.should_log_user(user):
            log.debug(f"Skipped audit log embed: actor {user.id} excluded by log policy.")
            return None

        embed = discord.Embed(description=title, color=color, timestamp=utc_now())
        if user:
            embed.set_author(name=f"@{user.name}", icon_url=user.display_avatar.url)
            self.add_footer_info(embed, user.id)
        return embed

    async def _build_audit_embed(self, guild: discord.Guild, action_type, target_id, title: str, color: int):
        user = await self.get_audit_log_user(guild, action_type, target_id)
        return self._build_audit_embed_from_user(user, title, color)

    def _get_archive_cog(self):
        return self.bot.get_cog("ArchiveCog")

    @commands.Cog.listener()
    async def on_raw_message_delete(self, payload):
        channel = self.get_log_channel("message_delete")
        if not channel or payload.channel_id == channel.id:
            return

        message = payload.cached_message
        channel_obj = self.bot.get_channel(payload.channel_id)
        channel_mention = channel_obj.mention if channel_obj else f"<#{payload.channel_id}>"
        title = Messages.LOG_MSG_DELETE.format(channel=channel_mention)

        if message:
            if not self.should_log_user(message.author, bool(message.guild)):
                log.debug(f"Skipped delete log for msg {payload.message_id}: author {message.author.id} excluded by log policy.")
                return
            embed = self.create_base_embed(message.author, title, Config.COLOR_DANGER)
            if message.content:
                embed.add_field(name=Messages.FIELD_CONTENT, value=message.content[:1024], inline=False)
            if message.attachments:
                attachments_text = "\n".join(a.url for a in message.attachments)[:1024]
                embed.add_field(name=Messages.FIELD_ATTACHMENTS, value=attachments_text, inline=False)
            self.add_footer_info(embed, message.author.id)
        else:
            archive_msg = None
            if Config.LOGGING.get("archive", {}).get("enabled", False):
                archive_cog = self._get_archive_cog()
                resolve_pending = getattr(archive_cog, "resolve_pending_message", None)
                if callable(resolve_pending):
                    typed_pending = cast(Callable[[int], Awaitable[dict | None]], resolve_pending)
                    archive_msg = await typed_pending(payload.message_id)
                if archive_msg is None:
                    archive_msg = await self.db.archive.get_message(payload.message_id)
            if not archive_msg:
                log.debug(f"Skipped delete log for uncached msg {payload.message_id}: not found in archive.")
                return
            if not self._is_archived_author_allowed(archive_msg["user_id"], archive_msg["is_bot"]):
                log.debug(f"Skipped delete log for archived msg {payload.message_id}: author {archive_msg['user_id']} excluded.")
                return

            embed = self._build_archived_embed(archive_msg, title, Config.COLOR_DANGER)
            embed.add_field(
                name=Messages.FIELD_CONTENT_ARCHIVED,
                value=(archive_msg["content"] or Messages.LOG_EMPTY_CONTENT)[:1024],
                inline=False,
            )
            if archive_msg["attachments"]:
                embed.add_field(name=Messages.FIELD_ATTACHMENTS, value=archive_msg["attachments"][:1024], inline=False)

        await self._send_embed(channel, embed)

    @commands.Cog.listener()
    async def on_raw_message_edit(self, payload):
        channel = self.get_log_channel("message_edit")
        if not channel or payload.channel_id == channel.id:
            return

        before_msg = payload.cached_message
        after_content = payload.data.get("content")
        channel_obj = self.bot.get_channel(payload.channel_id)
        channel_mention = channel_obj.mention if channel_obj else f"<#{payload.channel_id}>"
        title = Messages.LOG_MSG_EDIT.format(channel=channel_mention)

        if before_msg:
            if not self.should_log_user(before_msg.author, bool(before_msg.guild)):
                log.debug(f"Skipped edit log for cached msg {payload.message_id}: author {before_msg.author.id} excluded.")
                return
            if after_content is None or before_msg.content == after_content:
                return

            embed = self.create_base_embed(before_msg.author, title, Config.COLOR_WARNING)
            embed.add_field(name=Messages.FIELD_BEFORE, value=(before_msg.content or Messages.LOG_EMPTY_CONTENT)[:1024], inline=False)
            embed.add_field(name=Messages.FIELD_AFTER, value=(after_content or Messages.LOG_EMPTY_CONTENT)[:1024], inline=False)
            self.add_footer_info(embed, before_msg.author.id)
        else:
            author_data = payload.data.get("author", {})
            if not self._is_archived_author_allowed(author_data.get("id"), bool(author_data.get("bot"))):
                log.debug(f"Skipped edit log for uncached msg {payload.message_id}: payload author excluded.")
                return
            if after_content is None:
                log.debug(f"Skipped edit log for uncached msg {payload.message_id}: payload has no content.")
                return

            archive_msg = None
            if Config.LOGGING.get("archive", {}).get("enabled", False):
                archive_cog = self._get_archive_cog()
                resolve_fn = getattr(archive_cog, "resolve_edit_before_snapshot", None)
                if callable(resolve_fn):
                    typed_resolve = cast(
                        Callable[[int, str], Awaitable[tuple[bool, dict | None]]],
                        resolve_fn,
                    )
                    handled, resolved_msg = await typed_resolve(payload.message_id, after_content)
                    if handled:
                        archive_msg = resolved_msg
                    else:
                        archive_msg = await self.db.archive.get_message(payload.message_id)
                else:
                    archive_msg = await self.db.archive.get_message(payload.message_id)
            if not archive_msg:
                log.debug(f"Skipped edit log for uncached msg {payload.message_id}: not found in archive.")
                return
            if not self._is_archived_author_allowed(archive_msg["user_id"], archive_msg["is_bot"]):
                log.debug(f"Skipped edit log for archived msg {payload.message_id}: author {archive_msg['user_id']} excluded.")
                return

            before_content = archive_msg["content"]
            if before_content == after_content:
                return

            embed = self._build_archived_embed(
                archive_msg, title, Config.COLOR_WARNING, fallback_message_id=payload.message_id
            )
            embed.add_field(name=Messages.FIELD_BEFORE, value=(before_content or Messages.LOG_EMPTY_CONTENT)[:1024], inline=False)
            embed.add_field(name=Messages.FIELD_AFTER, value=(after_content or Messages.LOG_EMPTY_CONTENT)[:1024], inline=False)

        await self._send_embed(channel, embed)

    @commands.Cog.listener()
    async def on_member_join(self, member):
        if not self.should_log_user(member, is_guild=True):
            log.debug(f"Skipped member_join log for {member.id}: excluded by log policy.")
            return
        channel = self.get_log_channel("member_join")
        if not channel:
            return
        embed = self.create_base_embed(member, Messages.LOG_MEMBER_JOIN.format(user=member.mention), Config.COLOR_SUCCESS)
        embed.add_field(name=Messages.FIELD_MEMBER_COUNT, value=str(member.guild.member_count), inline=True)
        embed.add_field(name=Messages.FIELD_CREATED_AT, value=discord.utils.format_dt(member.created_at, "R"), inline=True)
        self.add_footer_info(embed, member.id)
        await self._send_embed(channel, embed)

    @commands.Cog.listener()
    async def on_member_remove(self, member):
        if not self.should_log_user(member, is_guild=True):
            log.debug(f"Skipped member_leave log for {member.id}: excluded by log policy.")
            return
        channel = self.get_log_channel("member_leave")
        if not channel:
            return
        embed = self.create_base_embed(member, Messages.LOG_MEMBER_LEAVE.format(user=member.mention), Config.COLOR_DANGER)
        embed.add_field(name=Messages.FIELD_MEMBER_COUNT, value=str(member.guild.member_count), inline=True)
        self.add_footer_info(embed, member.id)
        await self._send_embed(channel, embed)

    @commands.Cog.listener()
    async def on_member_ban(self, guild, user):
        if not self.should_log_user(user, is_guild=True):
            log.debug(f"Skipped member_ban log for {user.id}: excluded by log policy.")
            return
        channel = self.get_log_channel("member_ban")
        if not channel:
            return
        embed = self.create_base_embed(user, Messages.LOG_MEMBER_BAN.format(user=user.mention), Config.COLOR_DANGER)
        moderator = await self.get_audit_log_user(guild, discord.AuditLogAction.ban, user.id)
        if moderator:
            embed.add_field(name=Messages.FIELD_MODERATOR, value=moderator.mention, inline=True)
        self.add_footer_info(embed, user.id)
        await self._send_embed(channel, embed)

    @commands.Cog.listener()
    async def on_member_unban(self, guild, user):
        if not self.should_log_user(user, is_guild=True):
            log.debug(f"Skipped member_unban log for {user.id}: excluded by log policy.")
            return
        channel = self.get_log_channel("member_unban")
        if not channel:
            return
        embed = self.create_base_embed(user, Messages.LOG_MEMBER_UNBAN.format(user=user.mention), Config.COLOR_SUCCESS)
        moderator = await self.get_audit_log_user(guild, discord.AuditLogAction.unban, user.id)
        if moderator:
            embed.add_field(name=Messages.FIELD_MODERATOR, value=moderator.mention, inline=True)
        self.add_footer_info(embed, user.id)
        await self._send_embed(channel, embed)

    @commands.Cog.listener()
    async def on_member_update(self, before, after):
        if not self.should_log_user(after, is_guild=True):
            log.debug(f"Skipped member_update log for {after.id}: excluded by log policy.")
            return
        channel = self.get_log_channel("member_update")
        if not channel:
            return

        embed = self.create_base_embed(after, Messages.LOG_MEMBER_UPDATE.format(user=after.mention), Config.COLOR_WARNING)
        changes = False

        if before.nick != after.nick:
            embed.add_field(name=Messages.FIELD_NICKNAME, value=f"`{before.nick}` → `{after.nick}`", inline=False)
            changes = True

        if before.roles != after.roles:
            before_set = set(before.roles)
            after_set = set(after.roles)
            added = [r.mention for r in after.roles if r not in before_set]
            removed = [r.mention for r in before.roles if r not in after_set]
            if added:
                embed.add_field(name=Messages.FIELD_ROLES_ADDED, value=", ".join(added), inline=False)
                changes = True
            if removed:
                embed.add_field(name=Messages.FIELD_ROLES_REMOVED, value=", ".join(removed), inline=False)
                changes = True

        if not changes:
            return
        self.add_footer_info(embed, after.id)
        await self._send_embed(channel, embed)

    @commands.Cog.listener()
    async def on_guild_role_create(self, role):
        channel = self.get_log_channel("role_create")
        if not channel:
            return
        embed = await self._build_audit_embed(
            role.guild, discord.AuditLogAction.role_create, role.id,
            Messages.LOG_ROLE_CREATE.format(role=role.mention), Config.COLOR_SUCCESS,
        )
        if not embed:
            return
        embed.add_field(name=Messages.FIELD_NAME, value=role.name, inline=True)
        embed.add_field(name="ID", value=role.id, inline=True)
        await self._send_embed(channel, embed)

    @commands.Cog.listener()
    async def on_guild_role_delete(self, role):
        channel = self.get_log_channel("role_delete")
        if not channel:
            return
        embed = await self._build_audit_embed(
            role.guild, discord.AuditLogAction.role_delete, role.id,
            Messages.LOG_ROLE_DELETE.format(role=role.name), Config.COLOR_DANGER,
        )
        if not embed:
            return
        embed.add_field(name="ID", value=role.id, inline=True)
        await self._send_embed(channel, embed)

    @commands.Cog.listener()
    async def on_guild_role_update(self, before, after):
        channel = self.get_log_channel("role_update")
        if not channel:
            return
        if (
            before.name == after.name
            and before.color == after.color
            and before.hoist == after.hoist
            and before.mentionable == after.mentionable
        ):
            return

        embed = await self._build_audit_embed(
            after.guild, discord.AuditLogAction.role_update, after.id,
            Messages.LOG_ROLE_UPDATE.format(role=after.mention), Config.COLOR_WARNING,
        )
        if not embed:
            return
        if before.name != after.name:
            embed.add_field(name=Messages.FIELD_NAME, value=f"`{before.name}` → `{after.name}`", inline=False)
        if before.color != after.color:
            embed.add_field(name=Messages.FIELD_COLOR, value=f"`{before.color}` → `{after.color}`", inline=False)
        await self._send_embed(channel, embed)

    @commands.Cog.listener()
    async def on_guild_emojis_update(self, guild, before, after):
        channel_create = self.get_log_channel("emoji_create")
        channel_delete = self.get_log_channel("emoji_delete")
        channel_update = self.get_log_channel("emoji_update")

        before_ids = {e.id for e in before}
        after_ids = {e.id for e in after}

        if channel_create:
            created = [e for e in after if e.id not in before_ids]
            if created:
                creators = await self._get_audit_log_users_map(
                    guild, discord.AuditLogAction.emoji_create, {e.id for e in created}
                )
                for emoji in created:
                    embed = self._build_audit_embed_from_user(
                        creators.get(emoji.id),
                        Messages.LOG_EMOJI_CREATE.format(emoji=emoji),
                        Config.COLOR_SUCCESS,
                    )
                    if embed:
                        embed.add_field(name=Messages.FIELD_NAME, value=emoji.name, inline=True)
                        embed.add_field(name="ID", value=emoji.id, inline=True)
                        await self._send_embed(channel_create, embed)

        if channel_delete:
            deleted = [e for e in before if e.id not in after_ids]
            if deleted:
                deleters = await self._get_audit_log_users_map(
                    guild, discord.AuditLogAction.emoji_delete, {e.id for e in deleted}
                )
                for emoji in deleted:
                    embed = self._build_audit_embed_from_user(
                        deleters.get(emoji.id),
                        Messages.LOG_EMOJI_DELETE.format(emoji=f":{emoji.name}:"),
                        Config.COLOR_DANGER,
                    )
                    if embed:
                        embed.add_field(name="ID", value=emoji.id, inline=True)
                        await self._send_embed(channel_delete, embed)

        if channel_update:
            before_by_id = {e.id: e for e in before}
            renamed = [
                (before_by_id[a_emoji.id], a_emoji)
                for a_emoji in after
                if a_emoji.id in before_by_id and a_emoji.name != before_by_id[a_emoji.id].name
            ]
            if renamed:
                updaters = await self._get_audit_log_users_map(
                    guild, discord.AuditLogAction.emoji_update, {a.id for _b, a in renamed}
                )
                for b_emoji, a_emoji in renamed:
                    embed = self._build_audit_embed_from_user(
                        updaters.get(a_emoji.id),
                        Messages.LOG_EMOJI_UPDATE.format(emoji=a_emoji),
                        Config.COLOR_WARNING,
                    )
                    if embed:
                        embed.add_field(name=Messages.FIELD_NAME_CHANGE, value=f"`:{b_emoji.name}:` → `:{a_emoji.name}:`", inline=False)
                        await self._send_embed(channel_update, embed)

    @commands.Cog.listener()
    async def on_guild_channel_create(self, channel):
        log_channel = self.get_log_channel("channel_create")
        if not log_channel:
            return
        embed = await self._build_audit_embed(
            channel.guild, discord.AuditLogAction.channel_create, channel.id,
            Messages.LOG_CHAN_CREATE.format(channel=channel.mention), Config.COLOR_SUCCESS,
        )
        if not embed:
            return
        embed.add_field(name=Messages.FIELD_NAME, value=channel.name, inline=True)
        embed.add_field(name=Messages.FIELD_TYPE, value=str(channel.type), inline=True)
        await self._send_embed(log_channel, embed)

    @commands.Cog.listener()
    async def on_guild_channel_delete(self, channel):
        log_channel = self.get_log_channel("channel_delete")
        if not log_channel:
            return
        embed = await self._build_audit_embed(
            channel.guild, discord.AuditLogAction.channel_delete, channel.id,
            Messages.LOG_CHAN_DELETE.format(channel=channel.name), Config.COLOR_DANGER,
        )
        if not embed:
            return
        embed.add_field(name=Messages.FIELD_TYPE, value=str(channel.type), inline=True)
        await self._send_embed(log_channel, embed)

    @commands.Cog.listener()
    async def on_guild_channel_update(self, before, after):
        log_channel = self.get_log_channel("channel_update")
        if not log_channel:
            return
        if before.name == after.name and before.category == after.category:
            return
        embed = await self._build_audit_embed(
            after.guild, discord.AuditLogAction.channel_update, after.id,
            Messages.LOG_CHAN_UPDATE.format(channel=after.mention), Config.COLOR_WARNING,
        )
        if not embed:
            return
        if before.name != after.name:
            embed.add_field(name=Messages.FIELD_NAME, value=f"`{before.name}` → `{after.name}`", inline=False)
        if before.category != after.category:
            embed.add_field(name=Messages.FIELD_CATEGORY, value=f"`{before.category}` → `{after.category}`", inline=False)
        await self._send_embed(log_channel, embed)

    @commands.Cog.listener()
    async def on_voice_state_update(self, member, before, after):
        if not self.should_log_user(member, is_guild=True):
            log.debug(f"Skipped voice audit log for {member.id}: excluded by log policy.")
            return

        if before.channel is None and after.channel is not None:
            channel = self.get_log_channel("voice_join")
            if channel:
                embed = self.create_base_embed(member, Messages.LOG_VOICE_JOIN.format(user=member.mention), Config.COLOR_SUCCESS)
                embed.add_field(name=Messages.FIELD_CHANNEL, value=after.channel.name, inline=True)
                embed.add_field(name=Messages.FIELD_MEMBER_COUNT, value=str(len(after.channel.members)), inline=True)
                self.add_footer_info(embed, member.id)
                await self._send_embed(channel, embed)
        elif before.channel is not None and after.channel is None:
            channel = self.get_log_channel("voice_leave")
            if channel:
                embed = self.create_base_embed(member, Messages.LOG_VOICE_LEAVE.format(user=member.mention), Config.COLOR_DANGER)
                embed.add_field(name=Messages.FIELD_CHANNEL, value=before.channel.name, inline=True)
                embed.add_field(name=Messages.FIELD_MEMBER_COUNT, value=str(len(before.channel.members)), inline=True)
                self.add_footer_info(embed, member.id)
                await self._send_embed(channel, embed)
        elif before.channel is not None and after.channel is not None and before.channel != after.channel:
            channel = self.get_log_channel("voice_switch")
            if channel:
                embed = self.create_base_embed(member, Messages.LOG_VOICE_SWITCH.format(user=member.mention), Config.COLOR_WARNING)
                embed.add_field(name=Messages.FIELD_FROM, value=before.channel.name, inline=True)
                embed.add_field(name=Messages.FIELD_TO, value=after.channel.name, inline=True)
                self.add_footer_info(embed, member.id)
                await self._send_embed(channel, embed)

    @commands.Cog.listener()
    async def on_app_command_completion(
        self,
        interaction: discord.Interaction,
        command: discord.app_commands.Command | discord.app_commands.ContextMenu,
    ):
        channel = self.get_log_channel("command_logs")
        if not channel:
            return

        embed = self.create_base_embed(
            interaction.user, Messages.LOG_COMMAND_USED.format(command=command.qualified_name), Config.COLOR_PRIMARY
        )
        chan_display = getattr(interaction.channel, "mention", str(interaction.channel_id or "DM"))
        embed.add_field(name=Messages.FIELD_CHANNEL, value=chan_display, inline=True)

        data = getattr(interaction, "data", None)
        if isinstance(data, dict):
            raw_opts = data.get("options")
            if isinstance(raw_opts, list):
                opts = [f"`{opt.get('name')}`: `{opt.get('value')}`" for opt in raw_opts if isinstance(opt, dict)]
                if opts:
                    embed.add_field(name=Messages.FIELD_OPTIONS, value="\n".join(opts), inline=False)

        self.add_footer_info(embed, interaction.user.id)
        await self._send_embed(channel, embed)


async def setup(bot):
    await bot.add_cog(LoggingCog(bot))
