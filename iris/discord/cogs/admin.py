import discord
from discord import app_commands
from discord.ext import commands

from iris.config import Config, Messages, t
from iris.discord.base import IrisCog
from iris.discord.checks import is_owner_prefix, is_owner_slash
from iris.ui.views import AltAccountModal
from iris.utils import text_to_discord_file, utc_now


class AdminCog(IrisCog):
    def __init__(self, bot):
        self.db = bot.db
        super().__init__(bot)

    async def _run_reset(
        self,
        interaction: discord.Interaction,
        coro,
        success_msg: str,
        error_template: str = Messages.ERR_GENERIC,
        ephemeral: bool = True,
    ) -> None:
        try:
            await coro
            await interaction.response.send_message(success_msg, ephemeral=ephemeral)
        except Exception as e:
            await interaction.response.send_message(error_template.format(e=e), ephemeral=True)

    async def _sync_tree(self, guild: discord.Guild, mode: str | None = None) -> str:
        for cog in self.bot.cogs.values():
            if hasattr(cog, "refresh_descriptions"):
                cog.refresh_descriptions(guild)

        if mode == "global":
            synced = await self.bot.tree.sync()
            return f"Synced {len(synced)} commands globally."
        if mode == "copy":
            self.bot.tree.copy_global_to(guild=guild)
            synced = await self.bot.tree.sync(guild=guild)
            return f"Copied global and synced {len(synced)} commands to this guild."
        synced = await self.bot.tree.sync(guild=guild)
        return f"Synced {len(synced)} commands to this guild."

    @app_commands.command(name="reset-database", description=Messages.CMD_RESET_DB_DESC)
    @app_commands.default_permissions(administrator=True)
    @is_owner_slash()
    async def reset_database(self, interaction: discord.Interaction):
        await self._run_reset(
            interaction,
            self.db.analytics.reset_database(interaction.guild_id),
            Messages.DB_RESET_SUCCESS,
            error_template=Messages.DB_RESET_ERROR,
        )

    @app_commands.command(name="reset-games", description=Messages.CMD_RESET_GAMES_DESC)
    @app_commands.default_permissions(administrator=True)
    @is_owner_slash()
    async def reset_games(self, interaction: discord.Interaction):
        await self._run_reset(
            interaction,
            self.db.analytics.reset_tracked_games(interaction.guild_id),
            Messages.RESET_GAMES_SUCCESS,
        )

    @app_commands.command(name="reset-elites", description=Messages.CMD_RESET_ELITES_DESC)
    @app_commands.default_permissions(administrator=True)
    @is_owner_slash()
    async def reset_elites(self, interaction: discord.Interaction):
        await self._run_reset(
            interaction,
            self.db.analytics.reset_elite_history_data(interaction.guild_id),
            Messages.RESET_ELITES_SUCCESS,
        )

    @app_commands.command(name="reset-reaction-roles", description=Messages.CMD_RESET_RR_DESC)
    @app_commands.default_permissions(administrator=True)
    @is_owner_slash()
    async def reset_reaction_roles(self, interaction: discord.Interaction):
        await self._run_reset(
            interaction,
            self.db.analytics.reset_reaction_role_messages(interaction.guild_id),
            Messages.RESET_RR_SUCCESS,
        )

    @app_commands.command(name="list-roles", description=Messages.CMD_LIST_ROLES_DESC)
    @app_commands.default_permissions(administrator=True)
    @is_owner_slash()
    async def list_roles(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True)

        now = utc_now().strftime("%Y-%m-%d %H:%M:%S")
        title = f"--- ROLE LIST: {interaction.guild.name} ---\nGenerated: {now}\n"
        lines = [title, "-" * 60]

        elevated_names = {
            "manage_guild", "manage_roles", "manage_channels", "kick_members",
            "ban_members", "manage_messages", "mention_everyone", "view_audit_log",
        }
        roles = sorted(interaction.guild.roles, key=lambda r: r.position, reverse=True)

        for role in roles:
            if role.is_default() or role.permissions.administrator:
                continue

            lines.append(f"[{role.name}] (ID: {role.id})")
            elev_perms = [perm.replace("_", " ").title() for perm, val in role.permissions if val and perm in elevated_names]

            chan_details = []
            for channel in interaction.guild.channels:
                overwrite = channel.overwrites_for(role)
                if (overwrite.view_channel is True) or (overwrite.connect is True and isinstance(channel, discord.VoiceChannel)):
                    chan_details.append(f"#{channel.name}")

            if not elev_perms and not chan_details:
                lines.append("  -> Standard role / No specific permissions or channel access.")
            else:
                if elev_perms:
                    lines.append(f"  -> Elevated Permissions: {', '.join(elev_perms)}")
                if chan_details:
                    lines.append(f"  -> Specific Channel Access: {', '.join(chan_details)}")
            lines.append("")

        file = text_to_discord_file("\n".join(lines), f"roles_{interaction.guild_id}.txt")
        await interaction.followup.send(file=file, ephemeral=True)

    @app_commands.command(name="list-channels", description=Messages.CMD_LIST_CHANNELS_DESC)
    @app_commands.default_permissions(administrator=True)
    @is_owner_slash()
    async def list_channels(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True)

        now = utc_now().strftime("%Y-%m-%d %H:%M:%S")
        title = t("LIST_CHANNELS_TITLE", guild=interaction.guild.name, now=now)
        lines = [title, "-" * 60]

        all_channels = sorted(
            interaction.guild.channels,
            key=lambda c: (
                c.position if isinstance(c, discord.CategoryChannel) else (c.category.position if c.category else -1),
                0 if isinstance(c, discord.CategoryChannel) else 1,
                c.position,
            ),
        )

        type_map = {
            discord.ChannelType.text: "CHAN_TYPE_TEXT",
            discord.ChannelType.voice: "CHAN_TYPE_VOICE",
            discord.ChannelType.category: "CHAN_TYPE_CATEGORY",
            discord.ChannelType.news: "CHAN_TYPE_NEWS",
            discord.ChannelType.stage_voice: "CHAN_TYPE_STAGE",
            discord.ChannelType.forum: "CHAN_TYPE_FORUM",
        }

        for ch in all_channels:
            type_key = type_map.get(ch.type, "UNKNOWN")
            type_label = t(type_key)
            if not type_label or type_label == type_key:
                type_label = str(ch.type).upper()

            is_public = ch.permissions_for(interaction.guild.default_role).view_channel
            allowed_roles = []
            if not is_public:
                for target, overwrite in ch.overwrites.items():
                    if isinstance(target, discord.Role) and target != interaction.guild.default_role:
                        if overwrite.view_channel is True:
                            allowed_roles.append(target.name)

            vis_label = t("CHAN_PERMS_PUBLIC") if is_public else t("CHAN_PERMS_PRIVATE")
            perm_info = f" | {vis_label}"
            if allowed_roles:
                perm_info += f" ({t('CHAN_PERMS_ROLES')}: {', '.join(allowed_roles)})"

            indent = "  " if ch.category and not isinstance(ch, discord.CategoryChannel) else ""
            lines.append(f"{indent}[{type_label}] {ch.name} ({ch.id}){perm_info}")

        file = text_to_discord_file("\n".join(lines), f"channels_{interaction.guild_id}.txt")
        await interaction.followup.send(file=file, ephemeral=True)

    @commands.command(name=f"sync{Config.SUFFIX}", help=Messages.CMD_SYNC_DESC)
    @commands.guild_only()
    @is_owner_prefix()
    async def sync_prefix(self, ctx: commands.Context, spec: str | None = None):
        if Config.ADMIN_CHANNEL_ID != 0 and ctx.channel.id != Config.ADMIN_CHANNEL_ID:
            await ctx.send(Messages.ERR_ADMIN_ONLY.format(id=Config.ADMIN_CHANNEL_ID))
            return
        await ctx.send(await self._sync_tree(ctx.guild, spec))

    @commands.command(name=f"clear_commands{Config.SUFFIX}", help=Messages.CMD_CLEAR_HELP)
    @commands.guild_only()
    @is_owner_prefix()
    async def clear_commands_prefix(self, ctx: commands.Context):
        if Config.ADMIN_CHANNEL_ID != 0 and ctx.channel.id != Config.ADMIN_CHANNEL_ID:
            await ctx.send(Messages.ERR_ADMIN_ONLY.format(id=Config.ADMIN_CHANNEL_ID))
            return

        self.bot.tree.clear_commands(guild=None)
        await self.bot.tree.sync(guild=None)

        self.bot.tree.clear_commands(guild=ctx.guild)
        await self.bot.tree.sync(guild=ctx.guild)

        await ctx.send(Messages.CMD_CLEAR_DONE.format(cmd=f"{Config.PREFIX}sync{Config.SUFFIX}"))

    @app_commands.command(name="sync", description=Messages.CMD_SYNC_DESC)
    @app_commands.describe(mode=Messages.CMD_SYNC_MODE_DESC)
    @app_commands.default_permissions(administrator=True)
    @is_owner_slash()
    async def sync_slash(self, interaction: discord.Interaction, mode: str = "guild"):
        await interaction.response.defer(ephemeral=True)
        await interaction.followup.send(await self._sync_tree(interaction.guild, mode))

    @app_commands.command(name="link-alt", description=Messages.CMD_LINK_ALT_DESC)
    @app_commands.default_permissions(administrator=True)
    @is_owner_slash()
    async def link_alt(self, interaction: discord.Interaction):
        await interaction.response.send_modal(AltAccountModal())


async def setup(bot):
    await bot.add_cog(AdminCog(bot))
