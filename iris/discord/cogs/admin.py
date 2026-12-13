import discord
from discord import app_commands
from discord.ext import commands

from iris.config import Config, Messages, log
from iris.discord.base import IrisCog
from iris.discord.checks import is_owner_prefix, is_owner_slash


class AdminCog(IrisCog):
    def __init__(self, bot):
        super().__init__(bot)

    async def _sync_tree(self, guild: discord.Guild, mode: str | None = None) -> str:
        for cog in self.bot.cogs.values():
            if isinstance(cog, IrisCog):
                cog.refresh_descriptions(guild)

        if mode == "global":
            synced = await self.bot.tree.sync()
            return Messages.CMD_SYNC_GLOBAL.format(count=len(synced))
        if mode == "copy":
            self.bot.tree.copy_global_to(guild=guild)
            synced = await self.bot.tree.sync(guild=guild)
            return Messages.CMD_SYNC_COPY.format(count=len(synced))
        synced = await self.bot.tree.sync(guild=guild)
        return Messages.CMD_SYNC_GUILD.format(count=len(synced))

    @commands.command(name=f"sync{Config.SUFFIX}", help=Messages.CMD_SYNC_DESC)
    @commands.guild_only()
    @is_owner_prefix()
    async def sync_prefix(self, ctx: commands.Context, spec: str | None = None):
        guild = ctx.guild
        if guild is None:
            return
        if Config.ADMIN_CHANNEL_ID != 0 and ctx.channel.id != Config.ADMIN_CHANNEL_ID:
            log.warning(
                f"Blocked prefix sync by {ctx.author} ({ctx.author.id}) in disallowed channel {ctx.channel.id} "
                f"(expected {Config.ADMIN_CHANNEL_ID})."
            )
            await ctx.send(Messages.ERR_ADMIN_ONLY.format(id=Config.ADMIN_CHANNEL_ID))
            return
        await ctx.send(await self._sync_tree(guild, spec))
        log.info(f"Command tree synced via prefix by {ctx.author} ({ctx.author.id}) [mode={spec or 'guild'}] in {guild.name}")

    @commands.command(name=f"clear_commands{Config.SUFFIX}", help=Messages.CMD_CLEAR_HELP)
    @commands.guild_only()
    @is_owner_prefix()
    async def clear_commands_prefix(self, ctx: commands.Context):
        guild = ctx.guild
        if guild is None:
            return
        if Config.ADMIN_CHANNEL_ID != 0 and ctx.channel.id != Config.ADMIN_CHANNEL_ID:
            log.warning(
                f"Blocked prefix clear_commands by {ctx.author} ({ctx.author.id}) in disallowed channel {ctx.channel.id} "
                f"(expected {Config.ADMIN_CHANNEL_ID})."
            )
            await ctx.send(Messages.ERR_ADMIN_ONLY.format(id=Config.ADMIN_CHANNEL_ID))
            return

        self.bot.tree.clear_commands(guild=None)
        await self.bot.tree.sync(guild=None)

        self.bot.tree.clear_commands(guild=guild)
        await self.bot.tree.sync(guild=guild)

        await ctx.send(Messages.CMD_CLEAR_DONE.format(cmd=f"{Config.PREFIX}sync{Config.SUFFIX}"))
        log.warning(f"All global and guild slash commands cleared via prefix by {ctx.author} ({ctx.author.id}) in {guild.name}")

    @app_commands.command(name="sync", description=Messages.CMD_SYNC_DESC)
    @app_commands.describe(mode=Messages.CMD_SYNC_MODE_DESC)
    @app_commands.choices(
        mode=[
            app_commands.Choice(name=Messages.CHOICE_SYNC_GUILD, value="guild"),
            app_commands.Choice(name=Messages.CHOICE_SYNC_COPY, value="copy"),
            app_commands.Choice(name=Messages.CHOICE_SYNC_GLOBAL, value="global"),
        ]
    )
    @app_commands.default_permissions(administrator=True)
    @is_owner_slash()
    async def sync_slash(self, interaction: discord.Interaction, mode: str = "guild"):
        guild = interaction.guild
        if guild is None:
            return
        await interaction.response.defer(ephemeral=True)
        await interaction.followup.send(await self._sync_tree(guild, mode))
        log.info(f"Command tree synced via /sync by {interaction.user} ({interaction.user.id}) [mode={mode}] in {guild.name}")


async def setup(bot):
    await bot.add_cog(AdminCog(bot))
