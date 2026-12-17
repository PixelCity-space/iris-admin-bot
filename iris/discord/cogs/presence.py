import asyncio
import random
import time

import discord
from discord.ext import commands, tasks

from iris.config import Config, Messages, log
from iris.discord.base import NON_TRANSIENT_DB_ERRORS, TRANSIENT_TASK_ERRORS, log_task_error
from iris.services.elites import get_category_labels

_PRESENCE_CACHE_TTL_SECONDS = 600.0


class PresenceCog(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        self.db = bot.db
        self.current_index = 0
        self.categories = Config.PRESENCE_ROTATION
        self._elites_cache: tuple[tuple[int, ...], float, dict[str, int]] | None = None
        self._top_game_cache: tuple[int, int, float, str | None] | None = None

    async def cog_load(self) -> None:
        if not self.presence_task.is_running():
            self.presence_task.change_interval(minutes=Config.PRESENCE_ROTATION_MINUTES)
            self.presence_task.start()

    async def cog_unload(self) -> None:
        self.presence_task.cancel()

    @tasks.loop(minutes=5)
    async def presence_task(self):
        if not self.bot.is_ready():
            return

        category = "unknown"
        try:
            if not self.categories:
                activity = discord.Activity(type=discord.ActivityType.watching, name=Messages.PRESENCE_WATCHING)
                await self.bot.change_presence(activity=activity)
                return

            category = self.categories[self.current_index % len(self.categories)]
            self.current_index += 1
            activity = None

            if category == "stats":
                stat_type = random.choice(["players", "voice", "games"])
                if stat_type == "players":
                    playing = {mid for (mid, _gid, game) in self.bot.tracker.active_sessions if game != "Spotify"}
                    activity = discord.Activity(
                        type=discord.ActivityType.watching,
                        name=Messages.PRESENCE_WATCHING_PLAYERS.replace("{count}", str(len(playing))),
                    )
                elif stat_type == "voice":
                    count = len(self.bot.voice_tracker.active_sessions)
                    activity = discord.Activity(
                        type=discord.ActivityType.listening,
                        name=Messages.PRESENCE_LISTENING_VOICE.replace("{count}", str(count)),
                    )
                else:
                    active_games = {game for (_mid, _gid, game) in self.bot.tracker.active_sessions if game != "Spotify"}
                    activity = discord.Activity(
                        type=discord.ActivityType.watching,
                        name=Messages.PRESENCE_TRACKING_GAMES.replace("{count}", str(len(active_games))),
                    )

            elif category == "elites":
                gid = Config.GUILD_ID
                epoch = self.db.get_epoch("elites", gid)
                now_mono = time.monotonic()
                if (
                    self._elites_cache is not None
                    and self._elites_cache[0] == (gid, epoch)
                    and (now_mono - self._elites_cache[1]) < _PRESENCE_CACHE_TTL_SECONDS
                ):
                    elites = self._elites_cache[2]
                else:
                    elites = await self.db.elites.get_last_elites(gid)
                    if elites:
                        self._elites_cache = ((gid, epoch), now_mono, elites)

                if elites:
                    labels = get_category_labels()
                    valid_elites = {cat: uid for cat, uid in elites.items() if cat in labels}
                    if valid_elites:
                        cat, uid = random.choice(list(valid_elites.items()))
                        guild = self.bot.get_guild(gid)
                        member = guild.get_member(uid) if guild else None
                        user = member or self.bot.get_user(uid)
                        name = user.display_name if user else Messages.LB_UNKNOWN_USER.format(id=uid)
                        cat_name = labels[cat]
                        activity = discord.Activity(
                            type=discord.ActivityType.watching,
                            name=Messages.PRESENCE_PRAISING_ELITE.replace("{user}", name).replace("{category}", cat_name),
                        )
                    else:
                        log.debug(f"No active Elite categories found in elite_history for guild={gid}; falling back to sassy.")
                        category = "sassy"
                else:
                    log.debug(f"No elite_history records found for presence rotation in guild={gid}; falling back to sassy.")
                    category = "sassy"

            elif category == "games":
                gid = Config.GUILD_ID
                epoch = self.db.get_epoch("games", gid)
                now_mono = time.monotonic()
                if (
                    self._top_game_cache is not None
                    and self._top_game_cache[0] == gid
                    and self._top_game_cache[1] == epoch
                    and (now_mono - self._top_game_cache[2]) < _PRESENCE_CACHE_TTL_SECONDS
                ):
                    top_game = self._top_game_cache[3]
                else:
                    stats = await self.db.games.get_game_stats_report(gid, timeframe="monthly", limit=1)
                    top_game = stats[0][0] if stats else None
                    if top_game:
                        self._top_game_cache = (gid, epoch, now_mono, top_game)
                if top_game:
                    activity = discord.Activity(
                        type=discord.ActivityType.playing,
                        name=Messages.PRESENCE_TOP_GAME.replace("{game}", top_game),
                    )
                if not activity:
                    log.debug(f"No top game found for presence rotation in guild={gid}; falling back to sassy.")
                    category = "sassy"

            elif category != "sassy":
                raise ValueError(f"Unknown presence rotation category: {category!r}")

            if category == "sassy":
                sassy_msgs = [
                    Messages.PRESENCE_WATCHING,
                    Messages.PRESENCE_SASSY_1,
                    Messages.PRESENCE_SASSY_2,
                    Messages.PRESENCE_SASSY_3,
                    Messages.PRESENCE_SASSY_4,
                ]
                activity = discord.Activity(type=discord.ActivityType.watching, name=random.choice(sassy_msgs))

            if activity:
                if activity.name and len(activity.name) > 35:
                    activity.name = activity.name[:32] + "..."
                await self.bot.change_presence(activity=activity)
                log.debug(f"Presence updated to: {activity.name}")
        except NON_TRANSIENT_DB_ERRORS:
            raise
        except TRANSIENT_TASK_ERRORS as e:
            log.error(
                f"Error updating presence rotation (category={category}, guild={Config.GUILD_ID}): {e}",
                exc_info=True,
            )

    @presence_task.error
    async def on_presence_error(self, error: BaseException) -> None:
        log_task_error("presence_task", error)

    @presence_task.before_loop
    async def before_presence_task(self):
        await self.bot.wait_until_ready()
        if self.bot.startup_reconciled is not None and self.bot.get_cog("EventsCog") is not None:
            try:
                await asyncio.wait_for(self.bot.startup_reconciled.wait(), timeout=60.0)
            except TimeoutError:
                log.warning("PresenceCog startup wait timed out waiting for EventsCog reconciliation.")


async def setup(bot):
    await bot.add_cog(PresenceCog(bot))

