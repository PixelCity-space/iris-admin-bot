import discord
from discord import app_commands
from discord.ext import commands

from iris.config import Config, Messages, log
from iris.discord.base import send_interaction_error
from iris.rendering.charts import draw_user_activity_chart, render_chart_async
from iris.ui.views import ModernLeaderboardView, ModernProfileView
from iris.utils import ensure_utc, utc_now


class StatsCog(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        self.db = bot.db
        self.engine = bot.engine

    @app_commands.command(name="top", description=Messages.CMD_TOP_DESC)
    @app_commands.guild_only()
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
        guild = interaction.guild
        if guild is None:
            log.debug(f"Ignored /top command outside guild context by {interaction.user.id}.")
            await send_interaction_error(
                interaction,
                Messages.ERR_GENERIC.format(e="This command can only be used in a server."),
                context="/top (DM)",
            )
            return
        await interaction.response.defer(ephemeral=True)
        try:
            log.debug(f"/top invoked by {interaction.user.id} [timeframe={timeframe}] in guild={guild.id}")
            top_10, _ = await self.engine.get_leaderboard(
                guild, timeframe=timeframe, live_voice_sessions=self.bot.voice_tracker.active_sessions
            )
            view = ModernLeaderboardView(top_10, timeframe, guild)
            await interaction.followup.send(view=view, ephemeral=True)
        except Exception as e:
            log.error(
                f"Error in /top command (timeframe={timeframe}, guild={interaction.guild_id}, "
                f"channel={interaction.channel_id}, user={interaction.user.id}): {e}",
                exc_info=True,
            )
            await send_interaction_error(interaction, Messages.ERR_STATS_LOAD.format(e=e), context="/top")

    async def _prepare_profile(self, interaction, target_user, main_id, timeframe="me"):
        bundle = await self.engine.get_full_profile_bundle(
            interaction.guild,
            target_user,
            live_voice_sessions=self.bot.voice_tracker.active_sessions,
            social_days=Config.SOCIAL_STATS_DAYS,
            chart_days=7,
        )
        profile = bundle["profile"]
        if not profile:
            return None, None
        user = profile.user
        joined_at = profile.joined_at
        social = bundle["social"]
        partners = bundle["partners"]
        top_games = bundle["top_games"]
        avg_voice = bundle["avg_voice"]
        avg_daily = bundle["monthly_messages"] / Config.SOCIAL_STATS_DAYS
        daily_activity = bundle["daily_activity"]

        now_utc = utc_now()
        joined_utc = ensure_utc(joined_at) if joined_at else None
        tenure_days = max(0, (now_utc - joined_utc).days) if joined_utc else 0
        efficiency = profile.points / (tenure_days + 1)

        chart_file = None
        chart_url = None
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
            else:
                log.warning(f"Profile chart renderer returned None for user={main_id} in guild={interaction.guild_id}.")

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
    @app_commands.guild_only()
    @app_commands.checks.cooldown(1, 10.0, key=lambda i: (i.guild_id, i.user.id))
    async def me(self, interaction: discord.Interaction):
        guild = interaction.guild
        if guild is None:
            log.debug(f"Ignored /me command outside guild context by {interaction.user.id}.")
            await send_interaction_error(
                interaction,
                Messages.ERR_GENERIC.format(e="This command can only be used in a server."),
                context="/me (DM)",
            )
            return
        target = interaction.user
        main_id = Config.get_main_id(target.id)
        resolved_main = guild.get_member(main_id)
        if resolved_main is None and main_id != target.id:
            log.warning(
                f"/me lookup: linked main={main_id} not found in guild={guild.id}; "
                f"displaying profile using alt={target.id}."
            )
        main_member = resolved_main or target
        await interaction.response.defer(ephemeral=True)
        try:
            log.debug(f"/me invoked by {target.id} (main={main_id}) in guild={guild.id}")
            view, chart_file = await self._prepare_profile(interaction, main_member, main_id)
            if not view:
                log.debug(f"/me returned no activity data for main={main_id} in guild={guild.id}")
                await interaction.followup.send(Messages.ERR_NO_DATA, ephemeral=True)
                return
            if chart_file:
                await interaction.followup.send(view=view, file=chart_file, ephemeral=True)
            else:
                await interaction.followup.send(view=view, ephemeral=True)
        except Exception as e:
            log.error(f"Error in /me command (user={target.id}, main={main_id}, guild={guild.id}): {e}", exc_info=True)
            await send_interaction_error(interaction, Messages.ERR_STATS_LOAD.format(e=e), context="/me")

    @commands.Cog.listener()
    async def on_interaction(self, interaction: discord.Interaction):
        if interaction.type != discord.InteractionType.component:
            return
        data = interaction.data
        custom_id = str(data.get("custom_id", "")) if data else ""
        if not custom_id.startswith("top:"):
            return
        guild = interaction.guild
        if guild is None:
            await send_interaction_error(
                interaction,
                Messages.ERR_GENERIC.format(e="Guild context unavailable."),
                context="stats component",
            )
            return

        parts = custom_id.split(":")
        if len(parts) != 3:
            log.warning(
                f"Malformed stats component custom_id {custom_id!r} "
                f"(guild={interaction.guild_id}, user={interaction.user.id})."
            )
            await send_interaction_error(
                interaction,
                Messages.ERR_STATS_LOAD.format(e=f"Invalid component ID: {custom_id}"),
                context=f"stats component '{custom_id}'",
            )
            return
        action = parts[2]

        try:
            if action in ("weekly", "monthly", "alltime"):
                top_10, _ = await self.engine.get_leaderboard(
                    guild, timeframe=action, live_voice_sessions=self.bot.voice_tracker.active_sessions
                )
                view = ModernLeaderboardView(top_10, action, guild)
                await interaction.response.edit_message(view=view, attachments=[])
                return

            if action == "show_me":
                await interaction.response.defer(ephemeral=True)
                main_id = Config.get_main_id(interaction.user.id)
                resolved_main = guild.get_member(main_id)
                if resolved_main is None and main_id != interaction.user.id:
                    log.warning(
                        f"show_me lookup: linked main={main_id} not found in guild={guild.id}; "
                        f"displaying profile using alt={interaction.user.id}."
                    )
                main_member = resolved_main or interaction.user
                view, chart_file = await self._prepare_profile(interaction, main_member, main_id)
                if not view:
                    log.debug(f"show_me returned no activity data for main={main_id} in guild={guild.id}")
                    await interaction.followup.send(Messages.ERR_NO_DATA_PERIOD, ephemeral=True)
                    return
                if chart_file:
                    await interaction.followup.send(view=view, file=chart_file, ephemeral=True)
                else:
                    await interaction.followup.send(view=view, ephemeral=True)
                return

            log.warning(f"Unknown stats component action '{action}' in custom_id '{custom_id}' (guild={interaction.guild_id})")
            await send_interaction_error(
                interaction,
                Messages.ERR_STATS_LOAD.format(e=f"Unknown action: {action}"),
                context=f"stats component '{custom_id}'",
            )
        except Exception as e:
            log.error(
                f"Error handling stats component '{custom_id}' (guild={interaction.guild_id}, "
                f"channel={interaction.channel_id}, user={interaction.user.id}, "
                f"msg={getattr(getattr(interaction, 'message', None), 'id', None)}): {e}",
                exc_info=True,
            )
            await send_interaction_error(
                interaction,
                Messages.ERR_STATS_LOAD.format(e=e),
                context=f"stats component '{custom_id}'",
            )


async def setup(bot):
    await bot.add_cog(StatsCog(bot))
