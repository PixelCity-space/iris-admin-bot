import datetime

import discord
from discord import app_commands
from discord.ext import tasks

from iris.config import Config, Messages, get_feedback, log
from iris.discord.base import IrisCog
from iris.discord.checks import is_owner_slash
from iris.ui.icons import Icons
from iris.ui.views import ModernElitesView
from iris.utils import parse_color, utc_now

_CATEGORY_CONFIG_MAP = {
    "spotify": "spotify",
    "gamer_total": "godgamer",
    "gamer_variety": "godgamer",
    "streamer": "streamer",
    "media": "media",
}


class ElitesCog(IrisCog):
    def __init__(self, bot):
        self.db = bot.db
        super().__init__(bot)

    def cog_load(self):
        if not self.weekly_elites_task.is_running():
            self.weekly_elites_task.start()

    def cog_unload(self):
        self.weekly_elites_task.cancel()

    @staticmethod
    def _get_category_templates() -> dict[str, str]:
        return {
            "spotify": Messages.ELITE_SPOTIFY,
            "gamer_total": Messages.ELITE_GAMER_TOTAL,
            "gamer_variety": Messages.ELITE_GAMER_VARIETY,
            "streamer": Messages.ELITE_STREAMER,
            "media": Messages.ELITE_MEMELORD,
        }

    async def _setup_roles(self, guild: discord.Guild) -> None:
        role_configs = Config.ELITE_ROLES
        updates: dict[str, int] = {}

        for key, data in role_configs.items():
            if key in ("title", "footer") or not isinstance(data, dict):
                continue

            name = data.get("name", key)
            color_int = parse_color(data.get("color", "0xFFFFFF"), default=0xFFFFFF)
            role_id = data.get("role_id", 0)
            role = guild.get_role(role_id) if role_id else None

            if role:
                if role.name != name or role.color.value != color_int:
                    try:
                        await role.edit(
                            name=name,
                            color=discord.Color(color_int),
                            reason="Syncing elite role with config.json",
                        )
                        log.info(f"Synchronized role: {name} (ID: {role.id})")
                    except discord.Forbidden:
                        log.warning(f"Forbidden: Could not update role {name}.")
            else:
                role = discord.utils.get(guild.roles, name=name)
                if not role:
                    try:
                        role = await guild.create_role(
                            name=name,
                            color=discord.Color(color_int),
                            reason="Automated Elite System Setup",
                        )
                        log.info(f"Created role: {name}")
                    except discord.Forbidden:
                        log.error(f"Failed to create role {name}: Missing permissions.")
                        continue
                updates[key] = role.id

        if updates:
            Config.update_elite_role_ids(updates)
            log.info("Updated config.json with new elite role IDs.")

    @tasks.loop(minutes=30)
    async def weekly_elites_task(self):
        for guild in self.bot.guilds:
            await self._run_elite_logic(guild)

    @weekly_elites_task.before_loop
    async def before_weekly_elites_task(self):
        await self.bot.wait_until_ready()

    def _build_categories(self, guild: discord.Guild, stats: dict) -> dict[str, tuple]:
        templates = self._get_category_templates()
        categories = {}
        for cat_id, cfg_key in _CATEGORY_CONFIG_MAP.items():
            candidates = stats.get(cat_id, [])
            winner = self._get_eligible_elite(guild, candidates)
            cfg = Config.ELITE_ROLES.get(cfg_key, {})
            role_id = cfg.get("role_id", 0)
            msg_template = templates.get(cat_id, f"**{cfg.get('name', cat_id)}:** {{name}} ({{value}})")
            categories[cat_id] = (winner, role_id, msg_template)
        return categories

    async def _run_elite_logic(self, guild: discord.Guild, force: bool = False) -> None:
        now = utc_now()
        today = now.date()

        if not force:
            if now.weekday() != 0:
                return
            last_run = await self.db.elites.get_last_elites_run_date(guild.id)
            if last_run == today:
                return

        log.info(f"Starting Weekly Elite calculation (Force={force})...")
        await self._setup_roles(guild)

        start_date = today - datetime.timedelta(days=7)
        end_date = today - datetime.timedelta(days=1)
        stats = await self.db.elites.get_weekly_elite_stats(guild.id, start_date, end_date)
        categories = self._build_categories(guild, stats)

        last_elites = await self.db.elites.get_last_elites(guild.id)
        roles_to_remove = set()
        for category, user_id in last_elites.items():
            member = guild.get_member(user_id)
            if member:
                cfg_key = _CATEGORY_CONFIG_MAP.get(category)
                role_id = Config.ELITE_ROLES.get(cfg_key, {}).get("role_id", 0)
                if role_id:
                    roles_to_remove.add((member, role_id))

        for member, rid in roles_to_remove:
            role = guild.get_role(rid)
            if role and role in member.roles:
                try:
                    await member.remove_roles(role)
                except discord.Forbidden:
                    pass

        elite_announcement_data = {}
        hof_notices = []
        hof_role_id = Config.ELITE_ROLES.get("hall_of_fame", {}).get("role_id", 0)
        hof_role = guild.get_role(hof_role_id) if hof_role_id else None

        wins_cache: dict[int, int] = {}
        for cat_id, (data, role_id, msg_template) in categories.items():
            if not data:
                continue
            uid, val = data
            member = guild.get_member(uid)
            await self.db.elites.log_elite_win(uid, guild.id, cat_id, today)

            role = guild.get_role(role_id) if role_id else None
            if member and role:
                try:
                    await member.add_roles(role)
                except discord.Forbidden:
                    pass

            elite_announcement_data[cat_id] = (uid, val, msg_template)

            if uid not in wins_cache:
                wins = await self.db.elites.get_elite_wins(uid, guild.id)
                wins_cache[uid] = sum(wins.values())
            if wins_cache[uid] >= Config.ELITE_WIN_THRESHOLD and member and hof_role and hof_role not in member.roles:
                try:
                    await member.add_roles(hof_role)
                    hof_notices.append(Messages.ELITE_HALL_OF_FAME.format(name=f"**{member.display_name}**"))
                except discord.Forbidden:
                    pass

        stats_channel = self.bot.get_channel(Config.STATS_CHANNEL_ID)
        if stats_channel:
            view = ModernElitesView(guild, elite_announcement_data, hof_notices=hof_notices)
            await stats_channel.send(view=view)
            log.info(f"Weekly Elites announced in {stats_channel.name}")

    @app_commands.command(name="elite-force", description=Messages.CMD_ELITES_FORCE_DESC)
    @app_commands.default_permissions(administrator=True)
    @is_owner_slash()
    async def force_calculate_elites(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True)
        try:
            await self._run_elite_logic(interaction.guild, force=True)
            await interaction.followup.send(get_feedback("SUCCESS_ELITES_FORCED"), ephemeral=True)
        except Exception as e:
            log.error(f"Error in force_calculate_elites: {e}")
            await interaction.followup.send(get_feedback("ERR_GENERIC", e=e), ephemeral=True)

    @staticmethod
    def _get_eligible_elite(guild: discord.Guild, candidates):
        if not candidates:
            return None
        exclude_role_id = Config.ELITE_EXCLUDE_ROLE_ID
        for row in candidates:
            uid, val = row[0], row[1]
            member = guild.get_member(uid)
            if not member:
                continue
            if exclude_role_id != 0 and discord.utils.get(member.roles, id=exclude_role_id):
                continue
            return (uid, val)
        return None

    @discord.app_commands.command(name="elite-log", description=Messages.CMD_ELITE_LOG_DESC)
    async def elite_log(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True)
        rows = await self.db.elites.get_elite_log_summary(interaction.guild_id)
        if not rows:
            await interaction.followup.send(Messages.REPORT_ELITES_EMPTY, ephemeral=True)
            return

        user_wins: dict[int, dict[str, int]] = {}
        for r in rows:
            user_wins.setdefault(r["user_id"], {})[r["category"]] = r["wins"]

        cat_labels = {
            "spotify": f"{Icons.SPOTIFY} {Messages.CAT_SPOTIFY}",
            "gamer_total": f"{Icons.GAMER} {Messages.CAT_GAMER_TOTAL}",
            "gamer_variety": f"{Icons.VARIETY} {Messages.CAT_GAMER_VARIETY}",
            "streamer": f"{Icons.STREAMER} {Messages.CAT_STREAMER}",
            "media": f"{Icons.MEME} {Messages.CAT_MEME}",
        }

        embed = discord.Embed(title=f"{Icons.ELITE_LOG} {Messages.REPORT_ELITES_TITLE}", color=0xFFD700)
        for count, (uid, categories) in enumerate(user_wins.items()):
            if count >= 10:
                break
            member = interaction.guild.get_member(uid)
            name = member.display_name if member else f"Ismeretlen ({uid})"
            summary = [f"{cat_labels.get(cat, cat)}: {wins}x" for cat, wins in categories.items()]
            embed.add_field(name=name, value=" | ".join(summary), inline=False)

        await interaction.followup.send(embed=embed, ephemeral=True)

    @app_commands.command(name="test-weekly-layout", description=Messages.CMD_TEST_WEEKLY_LAYOUT_DESC)
    @app_commands.default_permissions(administrator=True)
    @is_owner_slash()
    async def test_weekly_layout(self, interaction: discord.Interaction):
        try:
            uid = interaction.user.id
            dummy_data = {
                "spotify": (uid, 120, Messages.ELITE_SPOTIFY),
                "gamer_total": (uid, 450, Messages.ELITE_GAMER_TOTAL),
                "gamer_variety": (uid, 5, Messages.ELITE_GAMER_VARIETY),
                "streamer": (uid, 60, Messages.ELITE_STREAMER),
                "media": (uid, 25, Messages.ELITE_MEMELORD),
            }
            dummy_hof = [
                Messages.ELITE_HALL_OF_FAME.format(
                    name=f"**{interaction.user.display_name}**",
                    threshold=Config.ELITE_WIN_THRESHOLD,
                )
            ]
            view = ModernElitesView(interaction.guild, dummy_data, hof_notices=dummy_hof)
            await interaction.response.send_message(view=view, ephemeral=True)
        except Exception as e:
            log.error(f"Error in test_weekly_layout: {e}", exc_info=True)
            await interaction.response.send_message(get_feedback("ERR_LAYOUT_TEST", e=e), ephemeral=True)

    @discord.app_commands.command(name="weekly-chances", description=Messages.CMD_WEEKLY_STANDINGS_DESC)
    async def weekly_chances(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True)
        now = utc_now()
        start_date = (now - datetime.timedelta(days=now.weekday())).date()
        today = now.date()

        stats = await self.db.elites.get_weekly_elite_stats(interaction.guild_id, start_date, today)
        categories = self._build_categories(interaction.guild, stats)

        elite_data = {}
        for cat_id, (data, _role_id, msg_template) in categories.items():
            if data:
                uid, val = data
                elite_data[cat_id] = (uid, val, msg_template)

        try:
            view = ModernElitesView(
                interaction.guild,
                elite_data,
                title=Messages.WEEKLY_STANDINGS_TITLE,
                footer=Messages.WEEKLY_STANDINGS_FOOTER,
            )
            await interaction.followup.send(view=view, ephemeral=True)
        except Exception as e:
            log.error(f"Error in weekly_chances: {e}")
            await interaction.followup.send(get_feedback("ERR_GENERIC", e=e), ephemeral=True)


async def setup(bot):
    await bot.add_cog(ElitesCog(bot))

