import random

import discord
from discord.ext import commands, tasks

from iris.config import Config, Messages, log


class PresenceCog(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        self.db = bot.db
        self.current_index = 0
        self.categories = Config.PRESENCE_ROTATION

    def cog_load(self):
        if not self.presence_task.is_running():
            self.presence_task.change_interval(minutes=Config.PRESENCE_ROTATION_MINUTES)
            self.presence_task.start()

    def cog_unload(self):
        self.presence_task.cancel()

    @tasks.loop(minutes=5)
    async def presence_task(self):
        if not self.bot.is_ready():
            return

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
                    playing = {mid for (mid, _gid, game) in self.bot.tracker.active_sessions.keys() if game != "Spotify"}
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
                    active_games = {game for (_mid, _gid, game) in self.bot.tracker.active_sessions.keys() if game != "Spotify"}
                    activity = discord.Activity(
                        type=discord.ActivityType.playing,
                        name=Messages.PRESENCE_TRACKING_GAMES.replace("{count}", str(len(active_games))),
                    )

            elif category == "elites":
                elites = {}
                for guild in self.bot.guilds:
                    elites.update(await self.db.elites.get_last_elites(guild.id))

                if elites:
                    cat, uid = random.choice(list(elites.items()))
                    user = self.bot.get_user(uid)
                    name = user.display_name if user else Messages.LB_UNKNOWN_USER.format(id=uid)
                    cat_map = {
                        "spotify": Messages.CAT_SPOTIFY,
                        "gamer_total": Messages.CAT_GAMER_TOTAL,
                        "gamer_variety": Messages.CAT_GAMER_VARIETY,
                        "streamer": Messages.CAT_STREAMER,
                        "media": Messages.CAT_MEME,
                    }
                    cat_name = cat_map.get(cat, cat)
                    activity = discord.Activity(
                        type=discord.ActivityType.watching,
                        name=Messages.PRESENCE_PRAISING_ELITE.replace("{user}", name).replace("{category}", cat_name),
                    )
                else:
                    category = "sassy"

            elif category == "games":
                if self.bot.guilds:
                    stats = await self.db.games.get_game_stats_report(self.bot.guilds[0].id, timeframe="monthly", limit=1)
                    if stats:
                        top_game = stats[0][0]
                        activity = discord.Activity(
                            type=discord.ActivityType.playing,
                            name=Messages.PRESENCE_TOP_GAME.replace("{game}", top_game),
                        )
                if not activity:
                    category = "sassy"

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
                if len(activity.name) > 35:
                    activity.name = activity.name[:32] + "..."
                await self.bot.change_presence(activity=activity)
                log.debug(f"Presence updated to: {activity.name}")
        except Exception as e:
            log.error(f"Error updating presence rotation: {e}", exc_info=True)

    @presence_task.before_loop
    async def before_presence_task(self):
        await self.bot.wait_until_ready()


async def setup(bot):
    await bot.add_cog(PresenceCog(bot))

