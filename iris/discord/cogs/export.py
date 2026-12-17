"""Discord Cog exposing owner-only /export server diagnostic snapshot command."""

import discord
from discord import app_commands
from discord.ext import commands

from iris.config import Config, Messages, get_feedback, log
from iris.discord.base import send_interaction_error
from iris.discord.checks import is_owner_slash
from iris.services.exporter import ServerExporter
from iris.utils import text_to_discord_file, utc_now


class ExportCog(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        self.db = bot.db
        self.exporter = ServerExporter(
            bot.db,
            bot.voice_tracker,
            activity_buffer=bot.activity_tracker.buffer,
        )

    @staticmethod
    def _build_export_summary_embed(
        guild: discord.Guild,
        section: str,
        days: int,
        summary: dict[str, int],
        now_str: str,
    ) -> discord.Embed:
        embed = discord.Embed(
            title=Messages.EXPORT_TITLE,
            description=Messages.EXPORT_DESC.format(section=section, guild=guild.name),
            color=Config.COLOR_SUCCESS,
        )
        if "roles" in summary:
            embed.add_field(
                name=Messages.EXPORT_FIELD_SERVER,
                value=Messages.EXPORT_VAL_SERVER.format(
                    roles=summary["roles"],
                    channels=summary["channels"],
                ),
                inline=True,
            )
        if "members_tracked" in summary:
            embed.add_field(
                name=Messages.EXPORT_FIELD_MEMBERS,
                value=Messages.EXPORT_VAL_MEMBERS.format(
                    total=summary["members_tracked"],
                    s1=summary["stage_1"],
                    s2=summary["stage_2"],
                ),
                inline=True,
            )
        if "tracked_games" in summary:
            embed.add_field(
                name=Messages.EXPORT_FIELD_GAMES,
                value=Messages.EXPORT_VAL_GAMES.format(
                    tracked=summary["tracked_games"],
                    monthly=summary["games_monthly"],
                    alltime=summary["games_alltime"],
                ),
                inline=True,
            )
        if "streams" in summary:
            embed.add_field(
                name=Messages.EXPORT_FIELD_LOGS,
                value=Messages.EXPORT_VAL_LOGS.format(
                    days=days,
                    streams=summary["streams"],
                    membership=summary["membership_logs"],
                    roles=summary["game_role_logs"],
                ),
                inline=True,
            )
        embed.set_footer(text=Messages.EXPORT_FOOTER.format(ts=now_str))
        return embed

    @app_commands.command(name="export", description=Messages.CMD_EXPORT_DESC)
    @app_commands.guild_only()
    @app_commands.describe(
        section=Messages.CMD_EXPORT_SECTION_DESC,
        days=Messages.CMD_EXPORT_DAYS_DESC,
    )
    @app_commands.choices(
        section=[
            app_commands.Choice(name=Messages.CHOICE_EXPORT_ALL, value="all"),
            app_commands.Choice(name=Messages.CHOICE_EXPORT_SERVER, value="server"),
            app_commands.Choice(name=Messages.CHOICE_EXPORT_MEMBERS, value="members"),
            app_commands.Choice(name=Messages.CHOICE_EXPORT_GAMES, value="games"),
            app_commands.Choice(name=Messages.CHOICE_EXPORT_LOGS, value="logs"),
        ]
    )
    @app_commands.default_permissions(administrator=True)
    @is_owner_slash()
    async def export_data(
        self,
        interaction: discord.Interaction,
        section: str = "all",
        days: app_commands.Range[int, 1, 365] = 30,
    ):
        guild = interaction.guild
        if guild is None:
            log.debug(f"Ignored /export command outside guild context by {interaction.user.id}.")
            await send_interaction_error(
                interaction,
                Messages.ERR_GENERIC.format(e="This command can only be used in a server."),
                context="/export (DM)",
            )
            return
        await interaction.response.defer(ephemeral=True)
        try:
            log.info(f"/export invoked by {interaction.user} ({interaction.user.id}) [section={section}, days={days}] in {guild.name}")
            payload, json_text = await self.exporter.build_export_with_json(guild, section=section, days=days)
            now = utc_now()
            filename = f"iris_export_{section}_{guild.id}_{now.strftime('%Y%m%d_%H%M%S')}.json"
            file = text_to_discord_file(json_text, filename)
            embed = self._build_export_summary_embed(
                guild,
                section,
                days,
                payload["meta"]["summary"],
                now.strftime("%Y-%m-%d %H:%M UTC"),
            )
            await interaction.followup.send(embed=embed, file=file, ephemeral=True)
        except Exception as e:
            log.error(
                f"Error in /export command (section={section}, days={days}, guild={guild.id}, "
                f"user={interaction.user.id}): {e}",
                exc_info=True,
            )
            await send_interaction_error(interaction, get_feedback("ERR_GENERIC", e=e), context=f"/export (section={section})")


async def setup(bot):
    await bot.add_cog(ExportCog(bot))

