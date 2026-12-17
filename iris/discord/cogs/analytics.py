"""Discord Cog exposing /server-analysis chart analytics command."""

import io

import discord
from discord import app_commands
from discord.ext import commands

from iris.config import Messages, get_feedback, log
from iris.discord.base import send_interaction_error
from iris.services.analytics import AnalyticsService, UnknownAnalysisTypeError


class AnalyticsCog(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        self.db = bot.db
        self.service = AnalyticsService(bot.db)

    @app_commands.command(name="server-analysis", description=Messages.CMD_SERVER_ANALYSIS_DESC)
    @app_commands.guild_only()
    @app_commands.describe(
        type=Messages.CMD_SERVER_ANALYSIS_TYPE_DESC,
        timeframe=Messages.CMD_SERVER_ANALYSIS_TF_DESC,
    )
    @app_commands.choices(
        type=[
            app_commands.Choice(name=Messages.CHOICE_ANALYSIS_PEAK, value="peak"),
            app_commands.Choice(name=Messages.CHOICE_ANALYSIS_VOICE, value="voice"),
            app_commands.Choice(name=Messages.CHOICE_ANALYSIS_DEDICATION, value="dedication"),
            app_commands.Choice(name=Messages.CHOICE_ANALYSIS_TEXT, value="text_channels"),
        ],
        timeframe=[
            app_commands.Choice(name=Messages.CHOICE_TF_WEEKLY, value="7"),
            app_commands.Choice(name=Messages.CHOICE_TF_MONTHLY, value="30"),
            app_commands.Choice(name=Messages.CHOICE_TF_ALLTIME, value="alltime"),
        ],
    )
    @app_commands.checks.cooldown(1, 15.0, key=lambda i: (i.guild_id, i.user.id))
    async def server_analysis(self, interaction: discord.Interaction, type: str, timeframe: str):
        guild = interaction.guild
        if guild is None:
            log.debug(f"Ignored /server-analysis command outside guild context by {interaction.user.id}.")
            await send_interaction_error(
                interaction,
                get_feedback("ERR_GENERIC", e="This command can only be used in a server."),
                context="/server-analysis (DM)",
            )
            return
        guild_id = guild.id
        await interaction.response.defer(ephemeral=True)
        try:
            result = await self.service.get_analysis_chart(guild, type, timeframe)
            if result is None:
                log.debug(
                    f"/server-analysis returned no data (type={type}, timeframe={timeframe}, "
                    f"guild={guild_id}, user={interaction.user.id})"
                )
                await interaction.followup.send(Messages.LB_EMPTY)
                return
            png_bytes, fname = result
            await interaction.followup.send(file=discord.File(fp=io.BytesIO(png_bytes), filename=fname))
        except UnknownAnalysisTypeError:
            log.warning(
                f"Unknown server-analysis type '{type}' requested in guild={guild_id} "
                f"by user={interaction.user.id}."
            )
            await interaction.followup.send(
                get_feedback("ERR_GENERIC", e=f"Unknown analysis type: {type}"),
                ephemeral=True,
            )
        except Exception as e:
            log.error(
                f"Error in /server-analysis (type={type}, timeframe={timeframe}, guild={interaction.guild_id}, "
                f"channel={interaction.channel_id}, user={interaction.user.id}): {e.__class__.__name__}: {e}",
                exc_info=True,
            )
            await send_interaction_error(
                interaction, get_feedback("ERR_GENERIC", e=e), context="/server-analysis"
            )


async def setup(bot):
    await bot.add_cog(AnalyticsCog(bot))

