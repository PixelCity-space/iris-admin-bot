import io
import time
from collections import OrderedDict

import discord
from discord import app_commands

from iris.config import Config, Messages, get_feedback, log
from iris.discord.base import IrisCog, send_interaction_error
from iris.discord.checks import is_owner_slash
from iris.rendering.charts import draw_peak_heatmap, draw_voice_usage_bars, render_chart_async
from iris.services.exporter import ServerExporter
from iris.utils import text_to_discord_file, utc_now

_ANALYSIS_CACHE_TTL_SECONDS = 120.0
_ANALYSIS_CACHE_MAX = 32


class ReportsCog(IrisCog):
    def __init__(self, bot):
        self.db = bot.db
        self.exporter = ServerExporter(bot.db, getattr(bot, "voice_tracker", None))
        self._analysis_cache: OrderedDict[tuple[int, str, int | None], tuple[float, bytes, str]] = OrderedDict()
        super().__init__(bot)

    def _get_cached_analysis(self, guild_id: int, chart_type: str, days: int | None) -> tuple[bytes, str] | None:
        key = (guild_id, chart_type, days)
        entry = self._analysis_cache.get(key)
        if entry is None:
            return None
        ts, png_bytes, fname = entry
        if (time.monotonic() - ts) < _ANALYSIS_CACHE_TTL_SECONDS:
            self._analysis_cache.move_to_end(key)
            return png_bytes, fname
        self._analysis_cache.pop(key, None)
        return None

    def _store_cached_analysis(
        self, guild_id: int, chart_type: str, days: int | None, png_bytes: bytes, fname: str
    ) -> None:
        key = (guild_id, chart_type, days)
        self._analysis_cache[key] = (time.monotonic(), png_bytes, fname)
        self._analysis_cache.move_to_end(key)
        while len(self._analysis_cache) > _ANALYSIS_CACHE_MAX:
            self._analysis_cache.popitem(last=False)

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
            log.error(f"Error in /export command (section={section}): {e}", exc_info=True)
            await send_interaction_error(interaction, get_feedback("ERR_GENERIC", e=e), context=f"/export (section={section})")

    @app_commands.command(name="server-analysis", description=Messages.CMD_SERVER_ANALYSIS_DESC)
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
            return
        guild_id = guild.id
        await interaction.response.defer(ephemeral=True)
        try:
            days = int(timeframe) if timeframe != "alltime" else None
            tf_name = timeframe if timeframe == "alltime" else f"{timeframe}d"

            cached = self._get_cached_analysis(guild_id, type, days)
            if cached is not None:
                log.debug(f"/server-analysis cache HIT: guild={guild_id}, type={type}, days={days}")
                png_bytes, fname = cached
                await interaction.followup.send(file=discord.File(fp=io.BytesIO(png_bytes), filename=fname))
                return
            log.debug(f"/server-analysis cache MISS: guild={guild_id}, type={type}, days={days}")

            if type == "peak":
                data = await self.db.analytics.get_peak_activity_raw(guild_id, days)
                if not data:
                    await interaction.followup.send(Messages.LB_EMPTY)
                    return

                day_names = [getattr(Messages, f"DAY_{i}") for i in range(7)]
                buf = await render_chart_async(
                    draw_peak_heatmap,
                    data,
                    Messages.CHART_PEAK_TITLE.format(tf=tf_name),
                    Messages.CHART_X_HOUR,
                    Messages.CHART_Y_DAY,
                    day_names,
                    cbar_label=Messages.VIS_EVENTS,
                )
                if buf is None:
                    await interaction.followup.send(Messages.LB_EMPTY)
                    return
                self._store_cached_analysis(guild_id, type, days, buf.getvalue(), "peak_heatmap.png")
                await interaction.followup.send(file=discord.File(fp=buf, filename="peak_heatmap.png"))
                return

            def _chan_name(cid: int, prefix: str = "") -> str:
                ch = guild.get_channel(cid)
                return f"{prefix}{ch.name}" if ch else (f"#{cid}" if prefix else Messages.UNKNOWN_CHANNEL.format(id=cid))

            def _member_name(uid: int) -> str:
                m = guild.get_member(uid)
                return m.display_name if m else Messages.LB_UNKNOWN_USER.format(id=uid)

            bar_specs = {
                "voice": (
                    self.db.analytics.get_voice_usage_raw,
                    lambda cid, mins: (_chan_name(cid), mins),
                    Messages.CHART_VOICE_TITLE.format(tf=tf_name),
                    Messages.CHART_Y_MINUTES,
                    Messages.FIELD_CHANNEL,
                    "voice_bars.png",
                    Messages.VIS_MIN_SUFFIX,
                ),
                "dedication": (
                    self.db.analytics.get_top_average_voice_duration,
                    lambda uid, avg_mins: (_member_name(uid), avg_mins),
                    Messages.CHART_DEDICATION_TITLE.format(tf=tf_name),
                    Messages.CHART_X_MIN_SESSION,
                    Messages.FIELD_NAME,
                    "dedication_bars.png",
                    Messages.VIS_MIN_SUFFIX,
                ),
                "text_channels": (
                    self.db.analytics.get_channel_activity_raw,
                    lambda cid, total: (_chan_name(cid, prefix="#"), total),
                    Messages.CHART_CHANNEL_TITLE.format(tf=tf_name),
                    Messages.CHART_Y_MESSAGES,
                    Messages.FIELD_CHANNEL,
                    "channel_bars.png",
                    "",
                ),
            }
            spec = bar_specs.get(type)
            if not spec:
                log.warning(f"Unknown server-analysis type '{type}' requested in guild {guild_id}.")
                await interaction.followup.send(get_feedback("ERR_GENERIC", e=f"Unknown analysis type: {type}"), ephemeral=True)
                return

            fetcher, mapper, title, x_lbl, y_lbl, fname, suffix = spec
            raw_data = await fetcher(guild_id, days)
            if not raw_data:
                await interaction.followup.send(Messages.LB_EMPTY)
                return
            buf = await render_chart_async(
                draw_voice_usage_bars,
                [mapper(k, v) for k, v in raw_data],
                title,
                x_lbl,
                y_lbl,
                min_suffix=suffix,
            )
            if buf is None:
                await interaction.followup.send(Messages.LB_EMPTY)
                return
            self._store_cached_analysis(guild_id, type, days, buf.getvalue(), fname)
            await interaction.followup.send(file=discord.File(fp=buf, filename=fname))
        except Exception as e:
            log.error(
                f"Error in /server-analysis (type={type}, timeframe={timeframe}, guild={interaction.guild_id}): "
                f"{e.__class__.__name__}: {e}",
                exc_info=True,
            )
            await send_interaction_error(
                interaction, get_feedback("ERR_GENERIC", e=e), context="/server-analysis"
            )


async def setup(bot):
    await bot.add_cog(ReportsCog(bot))
