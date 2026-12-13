import datetime
import math

import discord
from discord import app_commands

from iris.config import Config, Messages, get_feedback
from iris.discord.base import IrisCog
from iris.discord.checks import is_owner_slash
from iris.rendering.charts import draw_peak_heatmap, draw_voice_usage_bars, render_chart_async
from iris.utils import ensure_utc, text_to_discord_file, utc_now


def _format_ts(ts: datetime.datetime | datetime.date | None, fmt: str = "%Y-%m-%d %H:%M") -> str:
    if ts is None:
        return "---"
    return ts.strftime(fmt)


class ReportsCog(IrisCog):
    def __init__(self, bot):
        self.db = bot.db
        super().__init__(bot)

    @app_commands.command(name="status-report", description=Messages.CMD_STATUS_REPORT_DESC)
    @app_commands.default_permissions(administrator=True)
    @is_owner_slash()
    async def status_report(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True)

        try:
            now = utc_now()
            guild_data = await self.db.activity.get_all_guild_data(interaction.guild_id)
            r1 = interaction.guild.get_role(Config.STAGE_1_ROLE_ID)
            r2 = interaction.guild.get_role(Config.STAGE_2_ROLE_ID)
            lines = [Messages.REPORT_TITLE_HEADER.format(guild=interaction.guild.name, now=now)]

            for m in interaction.guild.members:
                if m.bot:
                    continue

                main_id = Config.get_main_id(m.id)
                is_alt = main_id != m.id
                d = guild_data.get(main_id)
                if not d:
                    continue

                name_display = str(m)[:25]
                if is_alt:
                    main_m = interaction.guild.get_member(main_id)
                    main_name = str(main_m)[:15] if main_m else f"{main_id} - left"
                    name_display = f"{name_display} (Main: {main_name})"

                voice_mins = d["voice_minutes"]
                session_key = (interaction.guild_id, main_id)
                if session_key in self.bot.active_voice_sessions:
                    sess = self.bot.active_voice_sessions[session_key]
                    voice_mins += max(0.0, (now - ensure_utc(sess.started_at)).total_seconds() / 60)

                s = Messages.REPORT_STAGE_NORMAL
                if r1 and r1 in m.roles:
                    s = Messages.REPORT_STAGE_1
                elif r2 and r2 in m.roles:
                    s = Messages.REPORT_STAGE_2

                if s == Messages.REPORT_STAGE_1:
                    det = Messages.REPORT_INACTIVE
                elif s == Messages.REPORT_STAGE_2 and d["returned_at"]:
                    diff = (now - ensure_utc(d["returned_at"])).total_seconds()
                    days_left = math.ceil((Config.STAGE_2_GRACE_DAYS * 86400 - diff) / 86400)
                    det = Messages.REPORT_S2_RETURN.format(days=max(0, days_left))
                else:
                    last_active = d.get("last_active")
                    if last_active:
                        diff = (now - ensure_utc(last_active)).total_seconds()
                        days_left = math.ceil((Config.STAGE_1_DAYS * 86400 - diff) / 86400)
                        det = Messages.REPORT_S1_LIMIT.format(days=max(0, days_left))
                    else:
                        det = "---"

                lines.append(
                    f"{name_display:<35} | {s:<12} | {d['message_count']:<4} | "
                    f"{d['reaction_count']:<4} | {int(voice_mins):<4} | {det}"
                )

            file = text_to_discord_file("\n".join(lines), f"report_{interaction.guild_id}.txt")
            await interaction.followup.send(file=file, ephemeral=True)
        except Exception as e:
            await interaction.followup.send(get_feedback("ERR_STATS_LOAD", e=e), ephemeral=True)

    async def _send_bar_chart(
        self,
        interaction: discord.Interaction,
        formatted_data: list[tuple[str, float | int]],
        title: str,
        x_label: str,
        y_label: str,
        filename: str,
        min_suffix: str = "m",
    ) -> None:
        buf = await render_chart_async(
            draw_voice_usage_bars,
            formatted_data,
            title,
            x_label,
            y_label,
            min_suffix=min_suffix,
        )
        await interaction.followup.send(file=discord.File(fp=buf, filename=filename))

    @app_commands.command(name="server-analysis", description=Messages.CMD_SERVER_ANALYSIS_DESC)
    @app_commands.describe(
        type=Messages.CMD_SERVER_ANALYSIS_TYPE_DESC,
        timeframe=Messages.CMD_SERVER_ANALYSIS_TF_DESC,
    )
    @app_commands.choices(
        type=[
            app_commands.Choice(name="Peak Activity Heatmap", value="peak"),
            app_commands.Choice(name="Voice Usage Ranking", value="voice"),
            app_commands.Choice(name="Voice Dedication (Longest Sessions)", value="dedication"),
            app_commands.Choice(name="Text Channel Activity", value="text_channels"),
        ],
        timeframe=[
            app_commands.Choice(name="Weekly (7d)", value="7"),
            app_commands.Choice(name="Monthly (30d)", value="30"),
            app_commands.Choice(name="All-time", value="alltime"),
        ],
    )
    async def server_analysis(self, interaction: discord.Interaction, type: str, timeframe: str):
        await interaction.response.defer(ephemeral=True)

        days = int(timeframe) if timeframe != "alltime" else None
        tf_name = timeframe if timeframe == "alltime" else f"{timeframe}d"

        if type == "peak":
            data = await self.db.analytics.get_peak_activity_raw(interaction.guild_id, days)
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
            await interaction.followup.send(file=discord.File(fp=buf, filename="peak_heatmap.png"))
            return

        def _chan_name(cid: int, prefix: str = "") -> str:
            ch = interaction.guild.get_channel(cid)
            return f"{prefix}{ch.name}" if ch else (f"#{cid}" if prefix else f"Unknown ({cid})")

        def _member_name(uid: int) -> str:
            m = interaction.guild.get_member(uid)
            return m.display_name if m else f"Unknown ({uid})"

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
                "m",
            ),
        }
        spec = bar_specs.get(type)
        if not spec:
            return

        fetcher, mapper, title, x_lbl, y_lbl, fname, suffix = spec
        raw_data = await fetcher(interaction.guild_id, days)
        if not raw_data:
            await interaction.followup.send(Messages.LB_EMPTY)
            return
        await self._send_bar_chart(
            interaction, [mapper(k, v) for k, v in raw_data], title, x_lbl, y_lbl, fname, min_suffix=suffix
        )

    @app_commands.command(name="game-details", description=Messages.CMD_GAME_DETAILS_DESC)
    @app_commands.describe(game=Messages.CMD_GAME_DETAILS_GAME_DESC)
    @app_commands.default_permissions(administrator=True)
    @is_owner_slash()
    async def game_details(self, interaction: discord.Interaction, game: str):
        await interaction.response.defer(ephemeral=True)

        raw_data = await self.db.games.get_game_top_players(interaction.guild_id, game)
        if not raw_data:
            await interaction.followup.send(Messages.GAME_REPORT_EMPTY, ephemeral=True)
            return

        now = utc_now().strftime("%Y-%m-%d %H:%M")
        header = Messages.GAME_DETAILS_HEADER
        report_lines = [
            Messages.GAME_DETAILS_TITLE.format(
                game=game,
                guild=interaction.guild.name,
                now=now,
                header=header,
                line="-" * len(header),
            )
        ]

        for i, (uid, mins, last_played) in enumerate(raw_data, 1):
            member = interaction.guild.get_member(uid)
            name = member.display_name if member else f"Unknown ({uid})"
            last_dt = _format_ts(last_played, "%Y-%m-%d")
            report_lines.append(f"{i:2}. | {name:<30} | {int(mins or 0):<10} | {last_dt}")

        file = text_to_discord_file("\n".join(report_lines), f"game_details_{interaction.guild_id}.txt")
        await interaction.followup.send(file=file, ephemeral=True)

    @game_details.autocomplete("game")
    async def game_details_autocomplete(self, interaction: discord.Interaction, current: str):
        games = await self.db.games.get_all_unique_games(interaction.guild_id)
        return [
            app_commands.Choice(name=g, value=g)
            for g in games
            if current.lower() in g.lower()
        ][:25]

    @app_commands.command(name="stream-history", description=Messages.CMD_STREAM_HISTORY_DESC)
    @app_commands.describe(days=Messages.CMD_STREAM_HISTORY_DAYS_DESC)
    @app_commands.default_permissions(administrator=True)
    @is_owner_slash()
    async def stream_history(self, interaction: discord.Interaction, days: int = 7):
        await interaction.response.defer(ephemeral=True)

        history = await self.db.voice.get_stream_history(interaction.guild_id, days=days)
        if not history:
            await interaction.followup.send(Messages.STREAM_HISTORY_EMPTY, ephemeral=True)
            return

        now_str = utc_now().strftime("%Y%m%d_%H%M%S")
        lines = [
            f"--- STREAM HISTORY: {interaction.guild.name} (Last {days} days) ---",
            f"{'Timestamp':<20} | {'User':<25} | {'Duration':<10} | {'Stream Content'}",
            "-" * 80,
        ]

        for user_id, start_time, duration, detail, _ in history:
            user = interaction.guild.get_member(user_id)
            user_name = user.display_name if user else f"Unknown ({user_id})"
            time_str = _format_ts(start_time, "%Y-%m-%d %H:%M")
            lines.append(f"{time_str:<20} | {user_name:<25} | {int(duration or 0):>3} min   | {detail}")

        file = text_to_discord_file("\n".join(lines), f"stream_history_{interaction.guild_id}_{now_str}.txt")
        await interaction.followup.send(
            Messages.STREAM_HISTORY_DONE.format(days=days, count=len(history)),
            file=file,
            ephemeral=True,
        )

    @app_commands.command(name="membership-logs", description=Messages.CMD_MEMBERSHIP_LOGS_DESC)
    @app_commands.default_permissions(administrator=True)
    @is_owner_slash()
    async def membership_logs(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True)

        try:
            logs = await self.db.activity.get_membership_logs(interaction.guild_id, limit=Config.REPORT_LOG_LIMIT)
            if not logs:
                await interaction.followup.send(Messages.MEMBERSHIP_LOG_EMPTY, ephemeral=True)
                return

            lines = [
                f"--- MEMBERSHIP LOG: {interaction.guild.name} ---",
                f"Generated: {utc_now().strftime('%Y-%m-%d %H:%M:%S')}",
                "",
                f"{'Timestamp':<20} | {'User ID':<20} | {'Username':<25} | {'Action':<10}",
                "-" * 80,
            ]

            for uid, action, ts in logs:
                m = interaction.guild.get_member(uid)
                name = str(m) if m else Messages.LB_UNKNOWN_USER.format(id=uid)
                display_ts = _format_ts(ts, "%Y-%m-%d %H:%M:%S")
                lines.append(f"{display_ts:<20} | {uid:<20} | {name[:25]:<25} | {action:<10}")

            file = text_to_discord_file("\n".join(lines), f"membership_log_{interaction.guild_id}.txt")
            await interaction.followup.send(
                content=Messages.MEMBERSHIP_LOG_DONE.format(count=len(logs)),
                file=file,
                ephemeral=True,
            )
        except Exception as e:
            await interaction.followup.send(f"❌ Error: {e}", ephemeral=True)

    @app_commands.command(name="game-role-report", description=Messages.CMD_GAME_ROLE_REPORT_DESC)
    @app_commands.default_permissions(administrator=True)
    @is_owner_slash()
    async def game_role_report(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True)

        history = await self.db.activity.get_role_history(interaction.guild_id, limit=Config.REPORT_LOG_LIMIT)
        if not history:
            await interaction.followup.send(Messages.REPORT_EMPTY_HISTORY, ephemeral=True)
            return

        now_utc = utc_now()
        lines = [Messages.ROLE_LOG_TITLE.format(guild=interaction.guild.name, now=now_utc)]

        for uid, role, action, ts in history:
            m = interaction.guild.get_member(uid)
            name = str(m) if m else Messages.LB_UNKNOWN_USER.format(id=uid)
            act_text = Messages.ROLE_LOG_REMOVED if action == "REMOVED" else Messages.ROLE_LOG_ADDED
            display_ts = _format_ts(ts, "%Y-%m-%d %H:%M:%S")
            lines.append(f"{display_ts:<20} | {name[:25]:<25} | {act_text:<10} | {role}")

        file = text_to_discord_file("\n".join(lines), f"role_log_{interaction.guild_id}.txt")
        await interaction.followup.send(file=file, ephemeral=True)


async def setup(bot):
    await bot.add_cog(ReportsCog(bot))

