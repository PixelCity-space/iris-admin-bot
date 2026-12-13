import asyncio

import discord
from discord import app_commands
from discord.ext import commands

from iris.config import Config, Messages, log
from iris.discord.base import IrisCog
from iris.discord.checks import has_owner_access
from iris.rendering.charts import draw_user_activity_chart, render_chart_async
from iris.ui.views import ModernLeaderboardView, ModernProfileView
from iris.utils import ensure_utc, utc_now


class StatsCog(IrisCog):
    def __init__(self, bot):
        self.db = bot.db
        self.engine = bot.engine
        super().__init__(bot)

    @app_commands.command(name="top", description=Messages.CMD_TOP_DESC)
    @app_commands.describe(timeframe=Messages.CMD_TOP_TF_DESC)
    @app_commands.checks.cooldown(1, 10.0, key=lambda i: (i.guild_id, i.user.id))
    async def top(self, interaction: discord.Interaction, timeframe: str = "alltime"):
        await interaction.response.defer(ephemeral=True)
        try:
            top_10, u_stats = await self.engine.get_leaderboard(
                interaction.guild, interaction.user, timeframe, self.bot.active_voice_sessions
            )
            view = ModernLeaderboardView(top_10, timeframe, interaction.guild, u_stats)
            await interaction.followup.send(view=view, ephemeral=True)
        except Exception as e:
            log.error(f"Error in top command: {e}", exc_info=True)
            await interaction.followup.send(Messages.ERR_STATS_LOAD.format(e=e), ephemeral=True)

    async def _prepare_profile(self, interaction, target_user, main_id, timeframe="me", static=False, shared_by=None):
        _, profile = await self.engine.get_leaderboard(
            interaction.guild,
            user=target_user,
            live_voice_sessions=self.bot.active_voice_sessions,
            timeframe="alltime" if timeframe == "me" else timeframe,
        )

        if not profile:
            return None, None
        user = profile.user

        social, partners, top_games, monthly_data, avg_voice, joined_at, daily_rows = await asyncio.gather(
            self.db.activity.get_user_social_stats(main_id, interaction.guild_id, days=Config.SOCIAL_STATS_DAYS),
            self.db.voice.get_top_voice_partners(main_id, interaction.guild_id, days=Config.SOCIAL_STATS_DAYS),
            self.db.games.get_user_top_games(main_id, interaction.guild_id, limit=3),
            self.db.activity.get_leaderboard_data(interaction.guild_id, days=Config.SOCIAL_STATS_DAYS),
            self.db.voice.get_user_average_voice_duration(main_id, interaction.guild_id),
            self.db.activity.get_user_join_date(main_id, interaction.guild_id),
            self.db.activity.get_user_daily_activity(main_id, interaction.guild_id, days=7),
        )

        user_monthly = monthly_data.get(main_id, {"messages": 0})
        avg_daily = user_monthly["messages"] / Config.SOCIAL_STATS_DAYS

        now_utc = utc_now()
        tenure_days = (now_utc - ensure_utc(joined_at)).days if joined_at else 0
        efficiency = profile.points / (tenure_days + 1) if tenure_days >= 0 else profile.points

        chart_file = None
        chart_url = None
        daily_activity = [(r[0], r[1], r[2]) for r in daily_rows]

        session_key = (interaction.guild_id, main_id)
        if daily_activity and session_key in self.bot.active_voice_sessions:
            d_str, d_points, d_voice = daily_activity[-1]
            sess = self.bot.active_voice_sessions[session_key]
            start = ensure_utc(sess.started_at)
            live_mins = max(0.0, (now_utc - start).total_seconds() / 60)
            live_points = live_mins * sess.multiplier
            daily_activity[-1] = (d_str, d_points + live_points, d_voice + live_mins)

        if daily_activity:
            chart_buf = await render_chart_async(
                draw_user_activity_chart,
                daily_activity,
                f"Activity: {user.display_name}",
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
            static=static,
            shared_by=shared_by,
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
        current_tf = parts[1] if len(parts) >= 2 else "alltime"
        action = parts[2] if len(parts) >= 3 else parts[1]

        if action in ("weekly", "monthly", "alltime"):
            top_10, u_stats = await self.engine.get_leaderboard(
                interaction.guild, interaction.user, action, self.bot.active_voice_sessions
            )
            view = ModernLeaderboardView(top_10, action, interaction.guild, u_stats)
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
            return

        if action == "share":
            if not await has_owner_access(self.bot, interaction.user, interaction.guild):
                await interaction.response.send_message(Messages.ERR_NO_PERMISSION, ephemeral=True)
                return

            chart_file = None
            if current_tf == "me":
                main_id = Config.get_main_id(interaction.user.id)
                main_member = interaction.guild.get_member(main_id) or interaction.user
                view_shared, chart_file = await self._prepare_profile(
                    interaction,
                    main_member,
                    main_id,
                    static=True,
                    shared_by=interaction.user.display_name,
                )
            else:
                top_10, u_stats = await self.engine.get_leaderboard(
                    interaction.guild, interaction.user, current_tf, self.bot.active_voice_sessions
                )
                view_shared = ModernLeaderboardView(
                    top_10,
                    current_tf,
                    interaction.guild,
                    u_stats,
                    static=True,
                    shared_by=interaction.user.display_name,
                )

            target_channel = self.bot.get_channel(Config.STATS_CHANNEL_ID) or interaction.channel
            if chart_file:
                await target_channel.send(view=view_shared, file=chart_file)
            else:
                await target_channel.send(view=view_shared)
            await interaction.response.send_message(Messages.SUCCESS_SHARED, ephemeral=True)


async def setup(bot):
    await bot.add_cog(StatsCog(bot))

