"""Shared base class for Iris cogs."""

import discord
from discord.ext import commands

from iris.utils import format_desc


class IrisCog(commands.Cog):
    """Base Cog providing shared slash command description formatting."""

    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self._init_descriptions()

    def _init_descriptions(self) -> None:
        bname = self.bot.user.name if self.bot.user else "Iris"
        for cmd in self.get_app_commands():
            if not hasattr(cmd, "_raw_desc"):
                cmd._raw_desc = cmd.description
            cmd.description = format_desc(cmd._raw_desc, bot_name=bname)

    def refresh_descriptions(self, guild: discord.Guild | None = None) -> None:
        """Re-format all slash command descriptions using actual names from the guild."""
        bname = self.bot.user.name if self.bot.user else "Iris"
        for cmd in self.get_app_commands():
            if hasattr(cmd, "_raw_desc"):
                cmd.description = format_desc(cmd._raw_desc, guild, bot_name=bname)

