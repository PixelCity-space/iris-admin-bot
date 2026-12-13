"""Real-time Discord audit log forwarder cog."""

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

    def get_log_channel(self, event_name: str):
        if not Config.LOGGING.get("enabled", False):
            return None

        event_cfg = Config.LOGGING.get("events", {}).get(event_name, {})
        if not event_cfg.get("enabled", False):
            return None

        channel_id = event_cfg.get("channel_id") or Config.LOGGING.get("global_channel_id")
        return self.bot.get_channel(int(channel_id)) if channel_id else None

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
            self.add_footer_info(embed, uid)
        elif fallback_message_id is not None:
            embed.set_footer(text=Messages.LOG_FOOTER_MSG_ID.format(id=fallback_message_id))
        return embed

    def should_log_user(self, user, is_guild: bool = True) -> bool:
        return is_loggable_user(self.bot.user, user, is_guild=is_guild)

    async def get_audit_log_user(
        self,
        guild: discord.Guild,
        action_type,
        target_id=None,
        max_age_seconds: int = 15,
    ):
        if not guild.me or not guild.me.guild_permissions.view_audit_log:
            return None
        now = utc_now()
        try:
            async for entry in guild.audit_logs(action=action_type, limit=5):
                if entry.created_at and (now - ensure_utc(entry.created_at)).total_seconds() > max_age_seconds:
                    break
                if target_id is None or (entry.target and entry.target.id == target_id):
                    return entry.user
        except discord.Forbidden:
            log.warning(f"Forbidden: Could not read audit logs for {action_type} in {guild.name}.")
        return None

    async def _build_audit_embed(self, guild: discord.Guild, action_type, target_id, title: str, color: int):
        user = await self.get_audit_log_user(guild, action_type, target_id)
        if user and not self.should_log_user(user):
            return None

        embed = discord.Embed(description=title, color=color, timestamp=utc_now())
        if user:
            embed.set_author(name=f"@{user.name}", icon_url=user.display_avatar.url)
            self.add_footer_info(embed, user.id)
        return embed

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
                archive_msg = await self.db.archive.get_message(payload.message_id)
            if not archive_msg or not self._is_archived_author_allowed(archive_msg["user_id"], archive_msg["is_bot"]):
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
                return
            if after_content is None:
                return

            archive_msg = None
            if Config.LOGGING.get("archive", {}).get("enabled", False):
                archive_msg = await self.db.archive.get_message(payload.message_id)
            if not archive_msg or not self._is_archived_author_allowed(archive_msg["user_id"], archive_msg["is_bot"]):
                return

            before_content = archive_msg["content"]
            if before_content == after_content:
                return
            await self.db.archive.update_message_content(payload.message_id, after_content)

            embed = self._build_archived_embed(
                archive_msg, title, Config.COLOR_WARNING, fallback_message_id=payload.message_id
            )
            embed.add_field(name=Messages.FIELD_BEFORE, value=(before_content or Messages.LOG_EMPTY_CONTENT)[:1024], inline=False)
            embed.add_field(name=Messages.FIELD_AFTER, value=(after_content or Messages.LOG_EMPTY_CONTENT)[:1024], inline=False)

        await self._send_embed(channel, embed)

    @commands.Cog.listener()
    async def on_member_join(self, member):
        if not self.should_log_user(member, is_guild=True):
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
            added = [r.mention for r in after.roles if r not in before.roles]
            removed = [r.mention for r in before.roles if r not in after.roles]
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

        if channel_create:
            for emoji in after:
                if emoji not in before:
                    embed = await self._build_audit_embed(
                        guild, discord.AuditLogAction.emoji_create, emoji.id,
                        Messages.LOG_EMOJI_CREATE.format(emoji=emoji), Config.COLOR_SUCCESS,
                    )
                    if embed:
                        embed.add_field(name=Messages.FIELD_NAME, value=emoji.name, inline=True)
                        embed.add_field(name="ID", value=emoji.id, inline=True)
                        await self._send_embed(channel_create, embed)

        if channel_delete:
            for emoji in before:
                if emoji not in after:
                    embed = await self._build_audit_embed(
                        guild, discord.AuditLogAction.emoji_delete, emoji.id,
                        Messages.LOG_EMOJI_DELETE.format(emoji=f":{emoji.name}:"), Config.COLOR_DANGER,
                    )
                    if embed:
                        embed.add_field(name="ID", value=emoji.id, inline=True)
                        await self._send_embed(channel_delete, embed)

        if channel_update:
            before_by_id = {e.id: e for e in before}
            for a_emoji in after:
                b_emoji = before_by_id.get(a_emoji.id)
                if b_emoji and a_emoji.name != b_emoji.name:
                    embed = await self._build_audit_embed(
                        guild, discord.AuditLogAction.emoji_update, a_emoji.id,
                        Messages.LOG_EMOJI_UPDATE.format(emoji=a_emoji), Config.COLOR_WARNING,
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

        if hasattr(interaction, "data") and isinstance(interaction.data, dict) and "options" in interaction.data:
            opts = [f"`{opt.get('name')}`: `{opt.get('value')}`" for opt in interaction.data["options"]]
            if opts:
                embed.add_field(name=Messages.FIELD_OPTIONS, value="\n".join(opts), inline=False)

        self.add_footer_info(embed, interaction.user.id)
        await self._send_embed(channel, embed)


async def setup(bot):
    await bot.add_cog(LoggingCog(bot))
