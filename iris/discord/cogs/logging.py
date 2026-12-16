"""Real-time Discord audit log forwarder cog."""

from collections.abc import Callable, Sequence
from typing import Any

import discord
from discord.ext import commands

from iris.config import Config, Messages, log
from iris.discord.checks import is_log_channel_or_thread, is_tracked_guild
from iris.services.archive_sync import extract_archive_content
from iris.services.audit_log import AuditLogService
from iris.ui.logging import LogCardView, LogField, build_member_log_card


class LoggingCog(commands.Cog):
    """Forwards real-time guild, message, voice, and command audit events to configured log channels."""

    def __init__(self, bot):
        self.bot = bot
        self.db = bot.db
        self.service = AuditLogService(bot)

    def get_log_channel(self, event_name: str):
        return self.service.get_log_channel(event_name)

    async def get_audit_log_user(
        self,
        guild: discord.Guild,
        action_type,
        target_id=None,
        max_age_seconds: int = 15,
    ):
        return await self.service.get_audit_log_user(
            guild, action_type, target_id=target_id, max_age_seconds=max_age_seconds
        )

    @staticmethod
    def create_member_card(
        member,
        title: str,
        color: int | str,
        fields: Sequence[LogField] = (),
    ) -> LogCardView:
        return build_member_log_card(member, title, color, fields=fields)

    def _is_log_channel_self(self, channel_id: int, log_channel, guild_id: int | None = None) -> bool:
        guild = self.bot.get_guild(guild_id) if guild_id else None
        resolved = self.bot.get_channel(channel_id)
        if resolved is None and guild is not None:
            resolved = guild.get_channel_or_thread(channel_id)
        return is_log_channel_or_thread(resolved if resolved is not None else channel_id, log_channel, guild=guild)

    def _is_payload_tracked(self, payload) -> bool:
        guild_id = getattr(payload, "guild_id", None)
        if guild_id is not None:
            return is_tracked_guild(guild_id)
        ch = self.bot.get_channel(getattr(payload, "channel_id", 0))
        ch_guild_id = getattr(getattr(ch, "guild", None), "id", None)
        return is_tracked_guild(ch_guild_id) if ch_guild_id is not None else False

    @commands.Cog.listener()
    async def on_raw_message_delete(self, payload):
        if not self._is_payload_tracked(payload):
            return
        channel = self.get_log_channel("message_delete")
        if not channel or self._is_log_channel_self(payload.channel_id, channel, getattr(payload, "guild_id", None)):
            return

        message = payload.cached_message
        channel_obj = self.bot.get_channel(payload.channel_id)
        channel_mention = channel_obj.mention if channel_obj else f"<#{payload.channel_id}>"
        title = Messages.LOG_MSG_DELETE.format(channel=channel_mention)

        if message:
            if not self.service.should_log_user(message.author, bool(message.guild)):
                log.debug(
                    f"Skipped delete log for msg {payload.message_id}: author {message.author.id} excluded by log policy."
                )
                return
            fields: list[LogField] = [
                LogField(Messages.FIELD_CONTENT, extract_archive_content(message) or Messages.LOG_EMPTY_CONTENT),
            ]
            if message.attachments:
                fields.append(LogField(Messages.FIELD_ATTACHMENTS, "\n".join(a.url for a in message.attachments)))
            view = self.create_member_card(message.author, title, Config.COLOR_DANGER, fields=fields)
        else:
            archive_msg = await self.service.resolve_deleted_archived_message(payload.message_id)
            if not archive_msg:
                log.debug(f"Skipped delete log for uncached msg {payload.message_id}: not found in archive.")
                return
            if not self.service.is_archived_author_allowed(archive_msg["user_id"], archive_msg["is_bot"]):
                log.debug(
                    f"Skipped delete log for archived msg {payload.message_id}: author {archive_msg['user_id']} excluded."
                )
                return

            fields = [
                LogField(Messages.FIELD_CONTENT_ARCHIVED, archive_msg["content"] or Messages.LOG_EMPTY_CONTENT),
            ]
            if archive_msg["attachments"]:
                fields.append(LogField(Messages.FIELD_ATTACHMENTS, archive_msg["attachments"]))
            view = self.service.build_archived_card(archive_msg, title, Config.COLOR_DANGER, fields=fields)

        await self.service.send_card(channel, view)

    @commands.Cog.listener()
    async def on_raw_bulk_message_delete(self, payload):
        if not self._is_payload_tracked(payload):
            return
        channel = self.get_log_channel("message_delete")
        if not channel or self._is_log_channel_self(payload.channel_id, channel, getattr(payload, "guild_id", None)):
            return

        message_ids: list[int] = list(getattr(payload, "message_ids", ()) or ())
        if not message_ids:
            return

        cached_by_id = {m.id: m for m in (getattr(payload, "cached_messages", ()) or ())}
        missing_ids: list[int] = [mid for mid in message_ids if mid not in cached_by_id]
        archived_map = await self.service.resolve_deleted_archived_messages_batch(missing_ids)

        excerpts: list[str] = []
        loggable_count = 0
        for mid in sorted(message_ids):
            cached = cached_by_id.get(mid)
            if cached is not None:
                if not self.service.should_log_user(cached.author, bool(cached.guild)):
                    continue
                loggable_count += 1
                if len(excerpts) < 15:
                    body = cached.content or (
                        ", ".join(a.url for a in cached.attachments) if cached.attachments else Messages.LOG_EMPTY_CONTENT
                    )
                    excerpts.append(f"• `@{cached.author.name}`: {body[:180]}")
            else:
                arch = archived_map.get(mid)
                if arch is not None:
                    if not self.service.is_archived_author_allowed(arch["user_id"], arch["is_bot"]):
                        continue
                    loggable_count += 1
                    if len(excerpts) < 15:
                        body = arch["content"] or arch["attachments"] or Messages.LOG_EMPTY_CONTENT
                        excerpts.append(f"• `@{arch['username']}`: {body[:180]}")
                else:
                    loggable_count += 1

        if loggable_count == 0:
            log.debug(
                f"Bulk delete in channel={payload.channel_id} (guild={getattr(payload, 'guild_id', None)}) "
                f"ignored: all {len(message_ids)} message(s) excluded by logging policy."
            )
            return

        channel_obj = self.bot.get_channel(payload.channel_id)
        channel_mention = channel_obj.mention if channel_obj else f"<#{payload.channel_id}>"
        title = Messages.LOG_MSG_BULK_DELETE.format(channel=channel_mention)

        guild_id = getattr(payload, "guild_id", None)
        guild = self.bot.get_guild(guild_id) if guild_id else None
        moderator = (
            await self.get_audit_log_user(guild, discord.AuditLogAction.message_bulk_delete)
            if guild is not None
            else None
        )

        fields: list[LogField] = [LogField(Messages.FIELD_DELETED_COUNT, loggable_count, inline=True)]
        if moderator:
            fields.append(LogField(Messages.FIELD_MODERATOR, moderator.mention, inline=True))
        if excerpts:
            fields.append(LogField(Messages.FIELD_CONTENT_ARCHIVED, "\n".join(excerpts)))

        view = self.service.build_audit_card_from_user(moderator, title, Config.COLOR_DANGER, fields=fields)
        if view:
            await self.service.send_card(channel, view)
        else:
            log.warning(
                f"Skipped bulk delete log card in channel={payload.channel_id} "
                f"(guild={getattr(payload, 'guild_id', None)}): build_audit_card_from_user returned None."
            )

    @commands.Cog.listener()
    async def on_raw_message_edit(self, payload):
        if not self._is_payload_tracked(payload):
            return
        channel = self.get_log_channel("message_edit")
        if not channel or self._is_log_channel_self(payload.channel_id, channel, getattr(payload, "guild_id", None)):
            return

        before_msg = payload.cached_message
        after_content = payload.data.get("content")
        channel_obj = self.bot.get_channel(payload.channel_id)
        channel_mention = channel_obj.mention if channel_obj else f"<#{payload.channel_id}>"
        title = Messages.LOG_MSG_EDIT.format(channel=channel_mention)

        if before_msg:
            if not self.service.should_log_user(before_msg.author, bool(before_msg.guild)):
                log.debug(
                    f"Skipped edit log for cached msg {payload.message_id}: author {before_msg.author.id} excluded."
                )
                return
            if after_content is None or before_msg.content == after_content:
                return

            fields = [
                LogField(Messages.FIELD_BEFORE, before_msg.content or Messages.LOG_EMPTY_CONTENT),
                LogField(Messages.FIELD_AFTER, after_content or Messages.LOG_EMPTY_CONTENT),
            ]
            view = self.create_member_card(before_msg.author, title, Config.COLOR_WARNING, fields=fields)
        else:
            author_data = payload.data.get("author", {})
            if not self.service.is_archived_author_allowed(author_data.get("id"), bool(author_data.get("bot"))):
                log.debug(f"Skipped edit log for uncached msg {payload.message_id}: payload author excluded.")
                return
            if after_content is None:
                log.debug(f"Skipped edit log for uncached msg {payload.message_id}: payload has no content.")
                return

            archive_msg = await self.service.resolve_edited_archived_message(payload.message_id, after_content)
            if not archive_msg:
                log.debug(f"Skipped edit log for uncached msg {payload.message_id}: not found in archive.")
                return
            if not self.service.is_archived_author_allowed(archive_msg["user_id"], archive_msg["is_bot"]):
                log.debug(
                    f"Skipped edit log for archived msg {payload.message_id}: author {archive_msg['user_id']} excluded."
                )
                return

            before_content = archive_msg["content"]
            if before_content == after_content:
                return

            fields = [
                LogField(Messages.FIELD_BEFORE, before_content or Messages.LOG_EMPTY_CONTENT),
                LogField(Messages.FIELD_AFTER, after_content or Messages.LOG_EMPTY_CONTENT),
            ]
            view = self.service.build_archived_card(
                archive_msg,
                title,
                Config.COLOR_WARNING,
                fields=fields,
                fallback_message_id=payload.message_id,
            )

        await self.service.send_card(channel, view)

    @commands.Cog.listener()
    async def on_member_join(self, member):
        if not is_tracked_guild(getattr(getattr(member, "guild", None), "id", None)):
            return
        if not self.service.should_log_user(member, is_guild=True):
            log.debug(f"Skipped member_join log for {member.id}: excluded by log policy.")
            return
        channel = self.get_log_channel("member_join")
        if not channel:
            return
        fields = [
            LogField(Messages.FIELD_MEMBER_COUNT, member.guild.member_count, inline=True),
            LogField(Messages.FIELD_CREATED_AT, discord.utils.format_dt(member.created_at, "R"), inline=True),
        ]
        view = self.create_member_card(
            member,
            Messages.LOG_MEMBER_JOIN.format(user=member.mention),
            Config.COLOR_SUCCESS,
            fields=fields,
        )
        await self.service.send_card(channel, view)

    @commands.Cog.listener()
    async def on_member_remove(self, member):
        if not is_tracked_guild(getattr(getattr(member, "guild", None), "id", None)):
            return
        if not self.service.should_log_user(member, is_guild=True):
            log.debug(f"Skipped member_leave log for {member.id}: excluded by log policy.")
            return
        channel = self.get_log_channel("member_leave")
        if not channel:
            return
        fields = [LogField(Messages.FIELD_MEMBER_COUNT, member.guild.member_count, inline=True)]
        view = self.create_member_card(
            member,
            Messages.LOG_MEMBER_LEAVE.format(user=member.mention),
            Config.COLOR_DANGER,
            fields=fields,
        )
        await self.service.send_card(channel, view)

    @commands.Cog.listener()
    async def on_member_ban(self, guild, user):
        if not is_tracked_guild(getattr(guild, "id", None)):
            return
        if not self.service.should_log_user(user, is_guild=True):
            log.debug(f"Skipped member_ban log for {user.id}: excluded by log policy.")
            return
        channel = self.get_log_channel("member_ban")
        if not channel:
            return
        moderator = await self.get_audit_log_user(guild, discord.AuditLogAction.ban, user.id)
        fields = [LogField(Messages.FIELD_MODERATOR, moderator.mention, inline=True)] if moderator else []
        view = self.create_member_card(
            user,
            Messages.LOG_MEMBER_BAN.format(user=user.mention),
            Config.COLOR_DANGER,
            fields=fields,
        )
        await self.service.send_card(channel, view)

    @commands.Cog.listener()
    async def on_member_unban(self, guild, user):
        if not is_tracked_guild(getattr(guild, "id", None)):
            return
        if not self.service.should_log_user(user, is_guild=True):
            log.debug(f"Skipped member_unban log for {user.id}: excluded by log policy.")
            return
        channel = self.get_log_channel("member_unban")
        if not channel:
            return
        moderator = await self.get_audit_log_user(guild, discord.AuditLogAction.unban, user.id)
        fields = [LogField(Messages.FIELD_MODERATOR, moderator.mention, inline=True)] if moderator else []
        view = self.create_member_card(
            user,
            Messages.LOG_MEMBER_UNBAN.format(user=user.mention),
            Config.COLOR_SUCCESS,
            fields=fields,
        )
        await self.service.send_card(channel, view)

    @commands.Cog.listener()
    async def on_member_update(self, before, after):
        guild_id = getattr(getattr(after, "guild", None), "id", None)
        if guild_id is not None and not is_tracked_guild(guild_id):
            return
        if not self.service.should_log_user(after, is_guild=True):
            log.debug(f"Skipped member_update log for {after.id}: excluded by log policy.")
            return
        channel = self.get_log_channel("member_update")
        if not channel:
            return

        fields: list[LogField] = []
        if before.nick != after.nick:
            fields.append(LogField(Messages.FIELD_NICKNAME, f"`{before.nick}` → `{after.nick}`"))

        if before.roles != after.roles:
            before_set = set(before.roles)
            after_set = set(after.roles)
            added = [r.mention for r in after.roles if r not in before_set]
            removed = [r.mention for r in before.roles if r not in after_set]
            if added:
                fields.append(LogField(Messages.FIELD_ROLES_ADDED, ", ".join(added)))
            if removed:
                fields.append(LogField(Messages.FIELD_ROLES_REMOVED, ", ".join(removed)))

        if not fields:
            return
        view = self.create_member_card(
            after,
            Messages.LOG_MEMBER_UPDATE.format(user=after.mention),
            Config.COLOR_WARNING,
            fields=fields,
        )
        await self.service.send_card(channel, view)

    @commands.Cog.listener()
    async def on_guild_role_create(self, role):
        if not is_tracked_guild(getattr(getattr(role, "guild", None), "id", None)):
            return
        channel = self.get_log_channel("role_create")
        if not channel:
            return
        fields = [
            LogField(Messages.FIELD_NAME, role.name, inline=True),
            LogField("ID", role.id, inline=True),
        ]
        await self.service.send_audit_card(
            channel,
            role.guild,
            discord.AuditLogAction.role_create,
            role.id,
            Messages.LOG_ROLE_CREATE.format(role=role.mention),
            Config.COLOR_SUCCESS,
            fields=fields,
        )

    @commands.Cog.listener()
    async def on_guild_role_delete(self, role):
        if not is_tracked_guild(getattr(getattr(role, "guild", None), "id", None)):
            return
        channel = self.get_log_channel("role_delete")
        if not channel:
            return
        fields = [LogField("ID", role.id, inline=True)]
        await self.service.send_audit_card(
            channel,
            role.guild,
            discord.AuditLogAction.role_delete,
            role.id,
            Messages.LOG_ROLE_DELETE.format(role=role.name),
            Config.COLOR_DANGER,
            fields=fields,
        )

    @commands.Cog.listener()
    async def on_guild_role_update(self, before, after):
        if not is_tracked_guild(getattr(getattr(after, "guild", None), "id", None)):
            return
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

        fields: list[LogField] = []
        if before.name != after.name:
            fields.append(LogField(Messages.FIELD_NAME, f"`{before.name}` → `{after.name}`"))
        if before.color != after.color:
            fields.append(LogField(Messages.FIELD_COLOR, f"`{before.color}` → `{after.color}`"))
        if before.hoist != after.hoist:
            fields.append(LogField("Hoist", f"`{before.hoist}` → `{after.hoist}`", inline=True))
        if before.mentionable != after.mentionable:
            fields.append(LogField("Mentionable", f"`{before.mentionable}` → `{after.mentionable}`", inline=True))
        if not fields:
            return

        await self.service.send_audit_card(
            channel,
            after.guild,
            discord.AuditLogAction.role_update,
            after.id,
            Messages.LOG_ROLE_UPDATE.format(role=after.mention),
            Config.COLOR_WARNING,
            fields=fields,
        )

    async def _send_emoji_audit_cards(
        self,
        channel,
        guild: discord.Guild,
        action_type,
        items: Sequence[Any],
        target_id_fn: Callable[[Any], int],
        build_spec_fn: Callable[[Any], tuple[str, int | str, list[LogField]]],
    ) -> None:
        if not channel or not items:
            return
        actors = await self.service.get_audit_log_users_map(
            guild, action_type, {target_id_fn(item) for item in items}
        )
        for item in items:
            title, color, fields = build_spec_fn(item)
            view = self.service.build_audit_card_from_user(
                actors.get(target_id_fn(item)),
                title,
                color,
                fields=fields,
            )
            if view:
                await self.service.send_card(channel, view)

    @commands.Cog.listener()
    async def on_guild_emojis_update(self, guild, before, after):
        if not is_tracked_guild(getattr(guild, "id", None)):
            return
        before_ids = {e.id for e in before}
        after_ids = {e.id for e in after}
        before_by_id = {e.id: e for e in before}

        await self._send_emoji_audit_cards(
            self.get_log_channel("emoji_create"),
            guild,
            discord.AuditLogAction.emoji_create,
            [e for e in after if e.id not in before_ids],
            lambda e: e.id,
            lambda e: (
                Messages.LOG_EMOJI_CREATE.format(emoji=e),
                Config.COLOR_SUCCESS,
                [LogField(Messages.FIELD_NAME, e.name, inline=True), LogField("ID", e.id, inline=True)],
            ),
        )
        await self._send_emoji_audit_cards(
            self.get_log_channel("emoji_delete"),
            guild,
            discord.AuditLogAction.emoji_delete,
            [e for e in before if e.id not in after_ids],
            lambda e: e.id,
            lambda e: (
                Messages.LOG_EMOJI_DELETE.format(emoji=f":{e.name}:"),
                Config.COLOR_DANGER,
                [LogField("ID", e.id, inline=True)],
            ),
        )
        renamed = [
            (before_by_id[a_emoji.id], a_emoji)
            for a_emoji in after
            if a_emoji.id in before_by_id and a_emoji.name != before_by_id[a_emoji.id].name
        ]
        await self._send_emoji_audit_cards(
            self.get_log_channel("emoji_update"),
            guild,
            discord.AuditLogAction.emoji_update,
            renamed,
            lambda pair: pair[1].id,
            lambda pair: (
                Messages.LOG_EMOJI_UPDATE.format(emoji=pair[1]),
                Config.COLOR_WARNING,
                [LogField(Messages.FIELD_NAME_CHANGE, f"`:{pair[0].name}:` → `:{pair[1].name}:`")],
            ),
        )

    @commands.Cog.listener()
    async def on_guild_channel_create(self, channel):
        if not is_tracked_guild(getattr(getattr(channel, "guild", None), "id", None)):
            return
        log_channel = self.get_log_channel("channel_create")
        if not log_channel:
            return
        fields = [
            LogField(Messages.FIELD_NAME, channel.name, inline=True),
            LogField(Messages.FIELD_TYPE, str(channel.type), inline=True),
        ]
        await self.service.send_audit_card(
            log_channel,
            channel.guild,
            discord.AuditLogAction.channel_create,
            channel.id,
            Messages.LOG_CHAN_CREATE.format(channel=channel.mention),
            Config.COLOR_SUCCESS,
            fields=fields,
        )

    @commands.Cog.listener()
    async def on_guild_channel_delete(self, channel):
        if not is_tracked_guild(getattr(getattr(channel, "guild", None), "id", None)):
            return
        log_channel = self.get_log_channel("channel_delete")
        if not log_channel:
            return
        fields = [LogField(Messages.FIELD_TYPE, str(channel.type), inline=True)]
        await self.service.send_audit_card(
            log_channel,
            channel.guild,
            discord.AuditLogAction.channel_delete,
            channel.id,
            Messages.LOG_CHAN_DELETE.format(channel=channel.name),
            Config.COLOR_DANGER,
            fields=fields,
        )

    @commands.Cog.listener()
    async def on_guild_channel_update(self, before, after):
        if not is_tracked_guild(getattr(getattr(after, "guild", None), "id", None)):
            return
        log_channel = self.get_log_channel("channel_update")
        if not log_channel:
            return
        if before.name == after.name and before.category == after.category:
            return
        fields: list[LogField] = []
        if before.name != after.name:
            fields.append(LogField(Messages.FIELD_NAME, f"`{before.name}` → `{after.name}`"))
        if before.category != after.category:
            fields.append(LogField(Messages.FIELD_CATEGORY, f"`{before.category}` → `{after.category}`"))

        await self.service.send_audit_card(
            log_channel,
            after.guild,
            discord.AuditLogAction.channel_update,
            after.id,
            Messages.LOG_CHAN_UPDATE.format(channel=after.mention),
            Config.COLOR_WARNING,
            fields=fields,
        )

    @commands.Cog.listener()
    async def on_voice_state_update(self, member, before, after):
        if not is_tracked_guild(getattr(getattr(member, "guild", None), "id", None)):
            return
        if not self.service.should_log_user(member, is_guild=True):
            log.debug(f"Skipped voice audit log for {member.id}: excluded by log policy.")
            return

        if before.channel is None and after.channel is not None:
            channel = self.get_log_channel("voice_join")
            if channel:
                fields = [
                    LogField(Messages.FIELD_CHANNEL, after.channel.name, inline=True),
                    LogField(Messages.FIELD_MEMBER_COUNT, len(after.channel.members), inline=True),
                ]
                view = self.create_member_card(
                    member,
                    Messages.LOG_VOICE_JOIN.format(user=member.mention),
                    Config.COLOR_SUCCESS,
                    fields=fields,
                )
                await self.service.send_card(channel, view)
        elif before.channel is not None and after.channel is None:
            channel = self.get_log_channel("voice_leave")
            if channel:
                fields = [
                    LogField(Messages.FIELD_CHANNEL, before.channel.name, inline=True),
                    LogField(Messages.FIELD_MEMBER_COUNT, len(before.channel.members), inline=True),
                ]
                view = self.create_member_card(
                    member,
                    Messages.LOG_VOICE_LEAVE.format(user=member.mention),
                    Config.COLOR_DANGER,
                    fields=fields,
                )
                await self.service.send_card(channel, view)
        elif before.channel is not None and after.channel is not None and before.channel != after.channel:
            channel = self.get_log_channel("voice_switch")
            if channel:
                fields = [
                    LogField(Messages.FIELD_FROM, before.channel.name, inline=True),
                    LogField(Messages.FIELD_TO, after.channel.name, inline=True),
                ]
                view = self.create_member_card(
                    member,
                    Messages.LOG_VOICE_SWITCH.format(user=member.mention),
                    Config.COLOR_WARNING,
                    fields=fields,
                )
                await self.service.send_card(channel, view)

    @classmethod
    def _format_command_options(cls, raw_opts: list[Any], prefix: str = "") -> list[str]:
        formatted: list[str] = []
        for opt in raw_opts:
            if not isinstance(opt, dict):
                continue
            name = opt.get("name")
            nested = opt.get("options")
            if isinstance(nested, list):
                sub_prefix = f"{prefix}{name}." if name else prefix
                formatted.extend(cls._format_command_options(nested, prefix=sub_prefix))
            elif "value" in opt:
                formatted.append(f"`{prefix}{name}`: `{opt.get('value')}`")
        return formatted

    @commands.Cog.listener()
    async def on_app_command_completion(
        self,
        interaction: discord.Interaction,
        command: discord.app_commands.Command | discord.app_commands.ContextMenu,
    ):
        if interaction.guild_id is not None and not is_tracked_guild(interaction.guild_id):
            return
        channel = self.get_log_channel("command_logs")
        if not channel:
            return

        chan_display = getattr(interaction.channel, "mention", str(interaction.channel_id or "DM"))
        fields: list[LogField] = [LogField(Messages.FIELD_CHANNEL, chan_display, inline=True)]

        data = getattr(interaction, "data", None)
        if isinstance(data, dict):
            raw_opts = data.get("options")
            if isinstance(raw_opts, list):
                opts = self._format_command_options(raw_opts)
                if opts:
                    fields.append(LogField(Messages.FIELD_OPTIONS, "\n".join(opts)))

        view = self.create_member_card(
            interaction.user,
            Messages.LOG_COMMAND_USED.format(command=command.qualified_name),
            Config.COLOR_PRIMARY,
            fields=fields,
        )
        await self.service.send_card(channel, view)


async def setup(bot):
    await bot.add_cog(LoggingCog(bot))
