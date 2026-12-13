import discord
from discord.ext import commands

from iris.config import Config
from iris.services.notifications import NotificationService


class BoostCog(commands.Cog):
    def __init__(self, bot):
        self.bot = bot

    @commands.Cog.listener()
    async def on_member_update(self, before: discord.Member, after: discord.Member):
        if before.bot:
            return
        if before.premium_since is None and after.premium_since is not None:
            await self.handle_boost(after)

    async def handle_boost(self, member: discord.Member):
        session = getattr(self.bot, "http_session", None)
        await NotificationService.send_notification(member, Config.BOOST, session=session)


async def setup(bot):
    await bot.add_cog(BoostCog(bot))

