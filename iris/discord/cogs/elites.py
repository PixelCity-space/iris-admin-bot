import asyncio
import datetime

import discord
from discord.ext import commands, tasks

from iris.config import Config, Messages, get_feedback, log
from iris.discord.base import IrisCog
from iris.ui.icons import Icons
from iris.ui.views import ModernEliteLogView, ModernElitesView
from iris.utils import parse_color, utc_now

_CATEGORY_CONFIG_MAP = {
    "spotify": "spotify",
    "gamer_total": "godgamer",
    "gamer_variety": "variety",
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
                            reason="Syncing elite role with config/elites.json",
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
            log.info("Updated config/elites.json with new elite role IDs.")

    @tasks.loop(minutes=30)
    async def weekly_elites_task(self):
        for guild in self.bot.guilds:
            try:
                await self._run_elite_logic(guild)
            except Exception as e:
                log.error(f"Error in weekly_elites_task for {guild.name}: {e}", exc_info=True)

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

    async def _run_elite_logic(self, guild: discord.Guild) -> None:
        now = utc_now()
        today = now.date()

        if now.weekday() != 0:
            return
        last_run = await self.db.elites.get_last_elites_run_date(guild.id)
        if last_run == today:
            return

        log.info("Starting Weekly Elite calculation (silent role assignment)...")
        await self._setup_roles(guild)

        start_date = today - datetime.timedelta(days=7)
        end_date = today - datetime.timedelta(days=1)
        stats = await self.db.elites.get_weekly_elite_stats(guild.id, start_date, end_date)
        categories = self._build_categories(guild, stats)

        last_elites = await self.db.elites.get_last_elites(guild.id)
        new_role_pairs: set[tuple[int, int]] = {
            (data[0], role_id)
            for data, role_id, _msg_template in categories.values()
            if data and role_id
        }
        roles_to_remove = set()
        for category, user_id in last_elites.items():
            member = guild.get_member(user_id)
            if member:
                cfg_key = _CATEGORY_CONFIG_MAP.get(category)
                role_id = Config.ELITE_ROLES.get(cfg_key, {}).get("role_id", 0)
                if role_id and (member.id, role_id) not in new_role_pairs:
                    roles_to_remove.add((member, role_id))

        async def _remove_prev_role(member: discord.Member, rid: int) -> None:
            role = guild.get_role(rid)
            if role and role in member.roles:
                try:
                    await member.remove_roles(role)
                except discord.Forbidden:
                    log.warning(
                        f"Forbidden: Could not remove previous Elite role '{role.name}' from {member.display_name} ({member.id}) in {guild.name}."
                    )

        if roles_to_remove:
            await asyncio.gather(*(_remove_prev_role(member, rid) for member, rid in roles_to_remove))

        hof_role_id = Config.ELITE_ROLES.get("hall_of_fame", {}).get("role_id", 0)
        hof_role = guild.get_role(hof_role_id) if hof_role_id else None

        winners = [
            (cat_id, data[0], role_id)
            for cat_id, (data, role_id, _msg_template) in categories.items()
            if data
        ]
        win_records = [(uid, guild.id, cat_id, today) for cat_id, uid, _rid in winners]
        unique_winner_uids = list({uid for _cat_id, uid, _rid in winners})

        await self.db.elites.log_elite_wins_batch(win_records)
        wins_totals = await self.db.elites.get_elite_wins_for_users(unique_winner_uids, guild.id)

        role_adds = []
        for _cat_id, uid, role_id in winners:
            member = guild.get_member(uid)
            role = guild.get_role(role_id) if role_id else None
            if member and role and role not in member.roles:
                role_adds.append(member.add_roles(role))

        hof_granted: set[int] = set()
        for _cat_id, uid, _role_id in winners:
            if uid in hof_granted:
                continue
            total_wins = wins_totals.get(uid, 0)
            if total_wins >= Config.ELITE_WIN_THRESHOLD:
                member = guild.get_member(uid)
                if member and hof_role and hof_role not in member.roles:
                    hof_granted.add(uid)
                    role_adds.append(member.add_roles(hof_role))
                    log.info(f"Granted GOAT / Hall of Fame role to {member.display_name} ({total_wins} wins)")

        if role_adds:
            results = await asyncio.gather(*role_adds, return_exceptions=True)
            for res in results:
                if isinstance(res, discord.Forbidden):
                    log.warning(f"Forbidden: Could not assign Elite/GOAT role in {guild.name}: {res}")
                elif isinstance(res, Exception):
                    raise res

        log.info(f"Weekly Elite silent update complete for {guild.name}: {len(winners)} category winners recorded.")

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

    @staticmethod
    def _get_category_labels() -> dict[str, str]:
        return {
            "spotify": f"{Icons.SPOTIFY} {Messages.CAT_SPOTIFY}",
            "gamer_total": f"{Icons.GAMER} {Messages.CAT_GAMER_TOTAL}",
            "gamer_variety": f"{Icons.VARIETY} {Messages.CAT_GAMER_VARIETY}",
            "streamer": f"{Icons.STREAMER} {Messages.CAT_STREAMER}",
            "media": f"{Icons.MEME} {Messages.CAT_MEME}",
        }

    @staticmethod
    def _build_personal_progress_lines(
        main_id: int,
        user_stats: dict,
        elite_data: dict,
    ) -> list[str]:
        specs = [
            ("spotify", Icons.SPOTIFY, Messages.CAT_SPOTIFY, Messages.VIS_MIN_SUFFIX),
            ("gamer_total", Icons.GAMER, Messages.CAT_GAMER_TOTAL, Messages.VIS_MIN_SUFFIX),
            ("gamer_variety", Icons.VARIETY, Messages.CAT_GAMER_VARIETY, ""),
            ("streamer", Icons.STREAMER, Messages.CAT_STREAMER, Messages.VIS_MIN_SUFFIX),
            ("media", Icons.MEME, Messages.CAT_MEME, ""),
        ]
        lines: list[str] = []
        for cat_id, icon, label, unit in specs:
            my_val = int(user_stats.get(cat_id, 0) or 0)
            leader_entry = elite_data.get(cat_id)
            if leader_entry:
                leader_id, leader_raw, _ = leader_entry
                leader_val = int(leader_raw or 0)
                progress = f"`{my_val}{unit} / {leader_val}{unit}`"
                if leader_id == main_id and leader_val > 0:
                    progress += f" — 👑 {Messages.WEEKLY_LEADING_TAG}"
            else:
                progress = f"`{my_val}{unit}`"
            lines.append(f"{icon} **{label}:** {progress}")
        return lines

    async def _build_weekly_view(self, guild: discord.Guild, user_id: int) -> ModernElitesView:
        now = utc_now()
        start_date = (now - datetime.timedelta(days=now.weekday())).date()
        today = now.date()
        main_id = Config.get_main_id(user_id)

        stats, user_stats, wins_map = await asyncio.gather(
            self.db.elites.get_weekly_elite_stats(guild.id, start_date, today),
            self.db.elites.get_user_weekly_elite_stats(main_id, guild.id, start_date, today),
            self.db.elites.get_elite_wins(main_id, guild.id),
        )
        categories = self._build_categories(guild, stats)

        elite_data = {}
        for cat_id, (data, _role_id, msg_template) in categories.items():
            if data:
                uid, val = data
                elite_data[cat_id] = (uid, val, msg_template)

        personal_lines = self._build_personal_progress_lines(main_id, user_stats, elite_data)
        own_wins = sum(wins_map.values()) if wins_map else 0
        return ModernElitesView(
            guild,
            elite_data,
            personal_lines=personal_lines,
            own_wins=own_wins,
            win_threshold=Config.ELITE_WIN_THRESHOLD,
        )

    async def _build_leaderboard_view(self, guild: discord.Guild) -> ModernEliteLogView:
        rows = await self.db.elites.get_elite_log_summary(guild.id)
        user_wins: dict[int, dict[str, int]] = {}
        for r in rows:
            user_wins.setdefault(r["user_id"], {})[r["category"]] = r["wins"]

        ranked_users = sorted(
            user_wins.items(),
            key=lambda item: sum(item[1].values()),
            reverse=True,
        )[:10]

        return ModernEliteLogView(
            guild,
            ranked_users,
            self._get_category_labels(),
            threshold=Config.ELITE_WIN_THRESHOLD,
        )

    @discord.app_commands.command(name="elites", description=Messages.CMD_ELITES_DESC)
    @discord.app_commands.checks.cooldown(1, 10.0, key=lambda i: (i.guild_id, i.user.id))
    async def elites(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True)
        try:
            view = await self._build_weekly_view(interaction.guild, interaction.user.id)
            await interaction.followup.send(view=view, ephemeral=True)
        except Exception as e:
            log.error(f"Error in elites command: {e}", exc_info=True)
            await interaction.followup.send(get_feedback("ERR_GENERIC", e=e), ephemeral=True)

    @commands.Cog.listener()
    async def on_interaction(self, interaction: discord.Interaction):
        if interaction.type != discord.InteractionType.component:
            return
        custom_id = (interaction.data or {}).get("custom_id", "")
        if not custom_id.startswith("elites:"):
            return

        tab = custom_id.split(":", 1)[1]
        if tab not in ("weekly", "leaderboard"):
            return
        try:
            await interaction.response.defer()
            if tab == "weekly":
                view = await self._build_weekly_view(interaction.guild, interaction.user.id)
            else:
                view = await self._build_leaderboard_view(interaction.guild)
            await interaction.edit_original_response(view=view)
        except Exception as e:
            log.error(f"Error handling elites tab '{tab}': {e}", exc_info=True)
            try:
                msg = get_feedback("ERR_GENERIC", e=e)
                if interaction.response.is_done():
                    await interaction.followup.send(msg, ephemeral=True)
                else:
                    await interaction.response.send_message(msg, ephemeral=True)
            except discord.HTTPException:
                pass


async def setup(bot):
    await bot.add_cog(ElitesCog(bot))
