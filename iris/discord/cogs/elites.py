"""Discord Cog exposing /elites command, tab navigation, and Monday scheduler."""

import discord
from discord.ext import commands, tasks

from iris.config import Config, Messages, get_feedback, log
from iris.discord.base import NON_TRANSIENT_DB_ERRORS, TRANSIENT_TASK_ERRORS, log_task_error, send_interaction_error
from iris.discord.role_provisioning import sync_elite_roles
from iris.services.elites import ElitesService, get_category_labels
from iris.ui.spotlight import (
    ModernEliteLogView,
    ModernElitesView,
    build_personal_progress_lines,
)
from iris.utils import utc_now


class ElitesCog(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        self.db = bot.db
        self.service = ElitesService(bot.db)

    async def cog_load(self) -> None:
        if not self.weekly_elites_task.is_running():
            self.weekly_elites_task.start()

    async def cog_unload(self) -> None:
        self.weekly_elites_task.cancel()

    @commands.Cog.listener()
    async def on_ready(self):
        for guild in self.bot.guilds:
            try:
                await sync_elite_roles(guild, self.db.elites)
            except NON_TRANSIENT_DB_ERRORS:
                raise
            except TRANSIENT_TASK_ERRORS as e:
                log.error(f"Error syncing elite roles on ready for {guild.name} ({guild.id}): {e}", exc_info=True)

    @tasks.loop(minutes=30)
    async def weekly_elites_task(self):
        now = utc_now()
        for guild in self.bot.guilds:
            try:
                await self.service.run_weekly_elites(guild, now=now)
            except NON_TRANSIENT_DB_ERRORS:
                raise
            except TRANSIENT_TASK_ERRORS as e:
                log.error(f"Error in weekly_elites_task for {guild.name} ({guild.id}): {e}", exc_info=True)

    @weekly_elites_task.error
    async def on_weekly_elites_error(self, error: BaseException) -> None:
        log_task_error("weekly_elites_task", error)

    @weekly_elites_task.before_loop
    async def before_weekly_elites_task(self):
        await self.bot.wait_until_ready()

    async def _build_weekly_view(self, guild: discord.Guild, user_id: int) -> ModernElitesView:
        buf = self.bot.activity_tracker.buffer
        if buf.has_pending_media(guild.id):
            flushed = await buf.flush()
            if not flushed:
                log.warning(f"Activity flush failed before /elites weekly view (guild={guild.id}, user={user_id}).")
        now = utc_now()
        elite_data, user_stats, own_wins, runner_ups, role_ids = await self.service.get_weekly_standings_data(
            guild, user_id, now=now
        )
        personal_lines = build_personal_progress_lines(Config.get_main_id(user_id), user_stats, elite_data)
        return ModernElitesView(
            guild,
            elite_data,
            personal_lines=personal_lines,
            own_wins=own_wins,
            win_threshold=Config.ELITE_WIN_THRESHOLD,
            runner_ups=runner_ups,
            role_ids=role_ids,
            now=now,
        )

    async def _build_leaderboard_view(self, guild: discord.Guild) -> ModernEliteLogView:
        ranked_users = await self.service.get_hall_of_fame_ranking(guild, limit=10)
        return ModernEliteLogView(
            guild,
            ranked_users,
            get_category_labels(),
            threshold=Config.ELITE_WIN_THRESHOLD,
        )

    @discord.app_commands.command(name="elites", description=Messages.CMD_ELITES_DESC)
    @discord.app_commands.guild_only()
    @discord.app_commands.checks.cooldown(1, 10.0, key=lambda i: (i.guild_id, i.user.id))
    async def elites(self, interaction: discord.Interaction):
        guild = interaction.guild
        if guild is None:
            log.debug(f"Ignored /elites command outside guild context by {interaction.user.id}.")
            await send_interaction_error(
                interaction,
                get_feedback("ERR_GENERIC", e="This command can only be used in a server."),
                context="/elites (DM)",
            )
            return
        await interaction.response.defer(ephemeral=True)
        try:
            log.debug(f"/elites invoked by {interaction.user.id} in guild={interaction.guild_id}")
            view = await self._build_weekly_view(guild, interaction.user.id)
            await interaction.followup.send(
                view=view,
                ephemeral=True,
                allowed_mentions=discord.AllowedMentions.none(),
            )
        except Exception as e:
            log.error(f"Error in /elites command (user={interaction.user.id}, guild={interaction.guild_id}): {e}", exc_info=True)
            await send_interaction_error(interaction, get_feedback("ERR_GENERIC", e=e), context="/elites")

    @commands.Cog.listener()
    async def on_interaction(self, interaction: discord.Interaction):
        if interaction.type != discord.InteractionType.component:
            return
        data = interaction.data
        custom_id = str(data.get("custom_id", "")) if data else ""
        if not custom_id.startswith("elites:"):
            return
        guild = interaction.guild
        if guild is None:
            await send_interaction_error(
                interaction,
                get_feedback("ERR_GENERIC", e="Guild context unavailable."),
                context="elites component",
            )
            return

        tab = custom_id.split(":", 1)[1]
        if tab not in ("weekly", "leaderboard"):
            log.warning(f"Unknown elites tab '{tab}' in custom_id '{custom_id}' (guild={interaction.guild_id})")
            await send_interaction_error(
                interaction,
                get_feedback("ERR_GENERIC", e=f"Unknown tab: {tab}"),
                context=f"elites tab '{custom_id}'",
            )
            return
        try:
            await interaction.response.defer()
            view: discord.ui.LayoutView
            if tab == "weekly":
                view = await self._build_weekly_view(guild, interaction.user.id)
            else:
                view = await self._build_leaderboard_view(guild)
            await interaction.edit_original_response(
                view=view,
                allowed_mentions=discord.AllowedMentions.none(),
            )
        except Exception as e:
            log.error(
                f"Error handling elites tab '{tab}' (guild={interaction.guild_id}, "
                f"channel={interaction.channel_id}, user={interaction.user.id}, "
                f"msg={getattr(getattr(interaction, 'message', None), 'id', None)}): {e}",
                exc_info=True,
            )
            await send_interaction_error(interaction, get_feedback("ERR_GENERIC", e=e), context=f"elites tab '{custom_id}'")


async def setup(bot):
    await bot.add_cog(ElitesCog(bot))
