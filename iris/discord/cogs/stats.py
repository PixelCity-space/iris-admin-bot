import asyncio
import datetime

import discord
from discord import app_commands
from discord.ext import commands

from iris.config import Config, Messages, log
from iris.discord.base import IrisCog
from iris.rendering.charts import draw_user_activity_chart, render_chart_async
from iris.ui.views import ModernLeaderboardView, ModernProfileView
from iris.utils import ensure_utc, utc_now, utc_today


class StatsCog(IrisCog):
    def __init__(self, bot):
        self.db = bot.db
        self.engine = bot.engine
        super().__init__(bot)

    @app_commands.command(name="top", description=Messages.CMD_TOP_DESC)
    @app_commands.describe(timeframe=Messages.CMD_TOP_TF_DESC)
    @app_commands.choices(
        timeframe=[
            app_commands.Choice(name=Messages.CHOICE_TF_WEEKLY, value="weekly"),
            app_commands.Choice(name=Messages.CHOICE_TF_MONTHLY, value="monthly"),
            app_commands.Choice(name=Messages.CHOICE_TF_ALLTIME, value="alltime"),
        ]
    )
    @app_commands.checks.cooldown(1, 10.0, key=lambda i: (i.guild_id, i.user.id))
    async def top(self, interaction: discord.Interaction, timeframe: str = "alltime"):
        await interaction.response.defer(ephemeral=True)
        try:
            top_10, _ = await self.engine.get_leaderboard(
                interaction.guild, timeframe=timeframe, live_voice_sessions=self.bot.voice_tracker.active_sessions
            )
            view = ModernLeaderboardView(top_10, timeframe, interaction.guild)
            await interaction.followup.send(view=view, ephemeral=True)
        except Exception as e:
            log.error(f"Error in top command: {e}", exc_info=True)
            await interaction.followup.send(Messages.ERR_STATS_LOAD.format(e=e), ephemeral=True)

    async def _prepare_profile(self, interaction, target_user, main_id, timeframe="me"):
        tf_norm = "alltime" if timeframe == "me" else timeframe
        window_days = max(7, Config.SOCIAL_STATS_DAYS)
        profile, social, partners, top_games, avg_voice, window_rows = await asyncio.gather(
            self.engine.get_user_profile(
                interaction.guild,
                target_user,
                timeframe=tf_norm,
                live_voice_sessions=self.bot.voice_tracker.active_sessions,
            ),
            self.db.activity.get_user_social_stats(main_id, interaction.guild_id, days=Config.SOCIAL_STATS_DAYS),
            self.db.voice.get_top_voice_partners(main_id, interaction.guild_id, days=Config.SOCIAL_STATS_DAYS),
            self.db.games.get_user_top_games(main_id, interaction.guild_id, limit=3),
            self.db.voice.get_user_average_voice_duration(main_id, interaction.guild_id),
            self.db.activity.get_user_daily_stats_window(main_id, interaction.guild_id, days=window_days),
        )

        if not profile:
            return None, None
        user = profile.user
        joined_at = profile.joined_at

        today = utc_today()
        social_cutoff = today - datetime.timedelta(days=Config.SOCIAL_STATS_DAYS)
        chart_cutoff = today - datetime.timedelta(days=7)

        monthly_messages = sum((r["messages"] or 0) for r in window_rows if r["date"] >= social_cutoff)
        avg_daily = monthly_messages / Config.SOCIAL_STATS_DAYS

        now_utc = utc_now()
        tenure_days = (now_utc - ensure_utc(joined_at)).days if joined_at else 0
        efficiency = profile.points / (tenure_days + 1) if tenure_days >= 0 else profile.points

        chart_file = None
        chart_url = None
        daily_activity = [
            (r["date"], r["points"], r["voice"])
            for r in window_rows
            if r["date"] >= chart_cutoff
        ]

        session_key = (interaction.guild_id, main_id)
        if daily_activity and session_key in self.bot.voice_tracker.active_sessions:
            d_str, d_points, d_voice = daily_activity[-1]
            sess = self.bot.voice_tracker.active_sessions[session_key]
            start = ensure_utc(sess.started_at)
            live_mins = max(0.0, (now_utc - start).total_seconds() / 60)
            live_points = live_mins * sess.multiplier
            daily_activity[-1] = (d_str, d_points + live_points, d_voice + live_mins)

        if daily_activity:
            chart_buf = await render_chart_async(
                draw_user_activity_chart,
                daily_activity,
                Messages.CHART_USER_ACTIVITY_TITLE.format(user=user.display_name),
                points_label=Messages.VIS_POINTS,
                voice_label=Messages.VIS_VOICE_MINS,
                y_points_label=Messages.VIS_ACTIVITY_POINTS,
                y_voice_label=Messages.VIS_VOICE_MINUTES,
            )
            if chart_buf:
                chart_file = discord.File(fp=chart_buf, filename="chart.png")
                chart_url = "attachment://chart.png"

        view = ModernProfileView(
            profile,
            social,
            partners,
            top_games,
            avg_daily,
            avg_voice,
            joined_at=joined_at,
            tenure_days=tenure_days,
            efficiency=efficiency,
            chart_url=chart_url,
            timeframe=timeframe,
        )
        return view, chart_file

    @app_commands.command(name="me", description=Messages.CMD_ME_MEMBER_DESC)
    @app_commands.checks.cooldown(1, 10.0, key=lambda i: (i.guild_id, i.user.id))
    async def me(self, interaction: discord.Interaction):
        target = interaction.user
        main_id = Config.get_main_id(target.id)
        main_member = interaction.guild.get_member(main_id) or target
        await interaction.response.defer(ephemeral=True)
        try:
            view, chart_file = await self._prepare_profile(interaction, main_member, main_id)
            if not view:
                await interaction.followup.send(Messages.ERR_NO_DATA, ephemeral=True)
                return
            if chart_file:
                await interaction.followup.send(view=view, file=chart_file, ephemeral=True)
            else:
                await interaction.followup.send(view=view, ephemeral=True)
        except Exception as e:
            log.error(f"Error in me command: {e}", exc_info=True)
            await interaction.followup.send(Messages.ERR_STATS_LOAD.format(e=e), ephemeral=True)

    @commands.Cog.listener()
    async def on_interaction(self, interaction: discord.Interaction):
        if interaction.type != discord.InteractionType.component:
            return
        custom_id = (interaction.data or {}).get("custom_id", "")
        if not custom_id.startswith("top:"):
            return

        parts = custom_id.split(":")
        action = parts[2] if len(parts) >= 3 else parts[1]

        try:
            if action in ("weekly", "monthly", "alltime"):
                top_10, _ = await self.engine.get_leaderboard(
                    interaction.guild, timeframe=action, live_voice_sessions=self.bot.voice_tracker.active_sessions
                )
                view = ModernLeaderboardView(top_10, action, interaction.guild)
                await interaction.response.edit_message(view=view)
                return

            if action == "show_me":
                await interaction.response.defer(ephemeral=True)
                main_id = Config.get_main_id(interaction.user.id)
                main_member = interaction.guild.get_member(main_id) or interaction.user
                view, chart_file = await self._prepare_profile(interaction, main_member, main_id)
                if not view:
                    await interaction.followup.send(Messages.ERR_NO_DATA_PERIOD, ephemeral=True)
                    return
                if chart_file:
                    await interaction.followup.send(view=view, file=chart_file, ephemeral=True)
                else:
                    await interaction.followup.send(view=view, ephemeral=True)
        except Exception as e:
            log.error(f"Error handling stats component '{custom_id}': {e}", exc_info=True)
            try:
                msg = Messages.ERR_STATS_LOAD.format(e=e)
                if interaction.response.is_done():
                    await interaction.followup.send(msg, ephemeral=True)
                else:
                    await interaction.response.send_message(msg, ephemeral=True)
            except discord.HTTPException:
                pass


async def setup(bot):
    await bot.add_cog(StatsCog(bot))
